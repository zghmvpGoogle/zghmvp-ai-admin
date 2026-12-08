"""评估报告第四批修复（E-09 跨零点导出北京时间 / PR #191 跟进 #7 在途删库孤儿目录跳过 / #9 线程池删目录）集成测试。"""

from __future__ import annotations

import asyncio
import io
import os
import secrets
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import unquote
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from pydantic import SecretStr
from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool

from app.auth.guard import get_clock
from app.auth.permissions import PermissionScope, list_permission_codes
from app.core.config_store import ConfigStore, bind_config_store
from app.core.secret_box import SecretBox, generate_encryption_key
from app.core.security import hash_password
from app.core.settings import AppEnv, Settings
from app.db.platform.accounts import PlatformAccount, PlatformAdmin, PlatformAdminStatus
from app.db.platform.audit import AuditActorType
from app.db.platform.plans import Plan
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.platform.tenants import Tenant, TenantLifecycleStatus
from app.db.tenant.announcements import (
    Announcement,
    AnnouncementReceipt,
    AnnouncementVersion,
)
from app.db.tenant.employees import EmployeeType
from app.main import create_app
from app.modules.audit.retention import run_platform_audit_retention
from app.modules.files import service as files_service
from app.modules.tenants.schemas import TenantDropDatabasePayload
from app.modules.tenants.service import (
    delete_tenant_execute,
    execute_tenant_database_drop,
    purge_deleted_tenant_storage,
)
from app.tasks.app import import_task_modules
from app.tenancy import (
    TenantEnginePool,
    bind_migration_database_url,
    create_tenant_database,
    dispose_all_tenant_engines,
    open_tenant_session,
    tenant_database_name,
)
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import (
    GOLDEN_ACCOUNT_PASSWORD,
    build_golden_sample,
    cleanup_golden_sample,
)


def test_e09_formal_export_and_announcement_xlsx_use_beijing_time_across_midnight(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """E-09：跨零点（2026-12-07 18:05Z -> 北京 12-08 02:05）导出水印、文件名与数据列均为北京时间。"""
    storage_root = tmp_path / "files_e09"
    storage_root.mkdir(parents=True, exist_ok=True)
    fixed_now = datetime(2026, 12, 7, 18, 5, 9, tzinfo=UTC)
    fixed_login_utc = datetime(2026, 12, 7, 16, 20, 30, tzinfo=UTC)  # 北京时间 2026-12-08 00:20:30

    with (
        temporary_platform_database(platform_admin_url) as (_db_name, p_url),
        bind_migration_database_url(p_url),
    ):
        sample = asyncio.run(build_golden_sample(p_url))
        settings = Settings(
            platform_database_url=SecretStr(p_url),
            token_signing_key=SecretStr(secrets.token_hex(32)),
            config_encryption_key=SecretStr(generate_encryption_key()),
            app_env=AppEnv.TEST,
            file_storage_root=storage_root,
        )
        app = create_app(settings=settings)
        app.dependency_overrides[get_clock] = lambda: lambda: fixed_now
        tenant_a = sample.tenants["A"]
        ann_id = uuid4()
        ver_id = uuid4()

        try:
            with TestClient(app, base_url="https://testserver") as client:
                r_login = client.post(
                    "/api/v1/session/login",
                    json={"login": tenant_a.initial_admin_username, "password": GOLDEN_ACCOUNT_PASSWORD},
                )
                assert r_login.status_code == 200, r_login.text
                pending_tok = str(r_login.json()["access_token"])
                r_enter = client.post(
                    "/api/v1/session/tenant",
                    headers={"Authorization": f"Bearer {pending_tok}"},
                    json={"tenant_id": str(tenant_a.tenant_id)},
                )
                assert r_enter.status_code == 200, r_enter.text
                auth_headers = {"Authorization": f"Bearer {r_enter.json()['access_token']}"}

                async def _seed_login_and_announcement() -> None:
                    engine = create_platform_engine(p_url)
                    factory = create_platform_session_factory(engine)
                    pool = TenantEnginePool()
                    try:
                        async with factory() as p_sess, p_sess.begin():
                            acc_row = await p_sess.get(PlatformAccount, tenant_a.initial_admin_account_id)
                            assert acc_row is not None
                            acc_row.last_login_at = fixed_login_utc

                        async with (
                            factory() as p_sess,
                            open_tenant_session(tenant_a.tenant_id, platform_session=p_sess, engine_pool=pool) as t_s,
                            t_s.begin(),
                        ):
                            admin_emp_row = (
                                await t_s.execute(
                                    text("SELECT id FROM employees WHERE account_id = :aid AND employee_type = :etype"),
                                    {"aid": tenant_a.initial_admin_account_id, "etype": EmployeeType.MEMBER.value},
                                )
                            ).one()
                            admin_emp_id = UUID(str(admin_emp_row[0]))
                            t_s.add(
                                Announcement(
                                    id=ann_id,
                                    owner_employee_id=admin_emp_id,
                                    status="published",
                                    version=1,
                                    title="时区一致性公告",
                                    summary="测试摘要",
                                    content={"type": "doc", "content": []},
                                    level="urgent",
                                    enforced=True,
                                    min_read_seconds=0,
                                    targets={"all": True},
                                    pinned=False,
                                    current_version_no=1,
                                )
                            )
                            await t_s.flush()
                            t_s.add(
                                AnnouncementVersion(
                                    id=ver_id,
                                    announcement_id=ann_id,
                                    version_no=1,
                                    status="active",
                                    title="时区一致性公告",
                                    summary="测试摘要",
                                    content={"type": "doc", "content": []},
                                    level="urgent",
                                    enforced=True,
                                    min_read_seconds=0,
                                    targets={"all": True},
                                    pinned=False,
                                    recipient_count=1,
                                    published_by_employee_id=admin_emp_id,
                                    publish_requested_at=fixed_login_utc,
                                    activated_at=fixed_login_utc,
                                )
                            )
                            await t_s.flush()
                            t_s.add(
                                AnnouncementReceipt(
                                    version_id=ver_id,
                                    recipient_employee_id=admin_emp_id,
                                    recipient_account_id=tenant_a.initial_admin_account_id,
                                    enforced=True,
                                    first_viewed_at=fixed_login_utc,
                                    acknowledged_at=fixed_now,
                                    remind_count=0,
                                )
                            )
                    finally:
                        await pool.dispose_all()
                        await engine.dispose()

                asyncio.run(_seed_login_and_announcement())

                # 1) 正式导出（员工列表）
                r_exp = client.post(
                    "/api/v1/tenant/users/exports",
                    headers=auth_headers,
                    json={"scope": "all_filtered", "query": {"page": 1, "page_size": 50}},
                )
                assert r_exp.status_code == 201, r_exp.text
                exp_json = r_exp.json()
                assert "20261208_020509.xlsx" in str(exp_json["file_name"])

                r_dl = client.get(
                    f"/api/v1/tenant/users/exports/{exp_json['export_id']}/file",
                    headers=auth_headers,
                )
                assert r_dl.status_code == 200, r_dl.text
                assert "20261208_020509.xlsx" in unquote(r_dl.headers.get("content-disposition", ""))
                wb = load_workbook(io.BytesIO(r_dl.content))
                ws = wb.active
                assert ws is not None
                row1 = str(ws.cell(row=1, column=1).value or "")
                assert "2026-12-08 02:05:09 (UTC+8)" in row1
                assert "2026-12-08 02:05:09 (UTC+8)" in str(ws.oddHeader.center.text or "")

                all_cells = "\n".join(
                    str(c) for r in ws.iter_rows(min_row=3, values_only=True) for c in r if c is not None
                )
                assert "2026-12-08 00:20:30 (UTC+8)" in all_cells
                assert " UTC" not in all_cells

                # 2) 公告阅读名单 .xlsx 导出
                r_ann = client.post(
                    f"/api/v1/tenant/announcements/{ann_id}/versions/{ver_id}/recipients/exports",
                    headers=auth_headers,
                )
                assert r_ann.status_code == 200, r_ann.text
                assert "20261208_020509.xlsx" in unquote(r_ann.headers.get("content-disposition", ""))

                wb_ann = load_workbook(io.BytesIO(r_ann.content))
                ws_ann = wb_ann.active
                assert ws_ann is not None
                assert "2026-12-08 02:05:09 (UTC+8)" in str(ws_ann.cell(row=1, column=1).value or "")
                assert str(ws_ann.cell(row=3, column=4).value) == "2026-12-08 00:20:30 (UTC+8)"
                assert str(ws_ann.cell(row=3, column=5).value) == "2026-12-08 02:05:09 (UTC+8)"
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_items_7_and_9_orphan_sweep_skips_inflight_drop_and_deletions_run_off_event_loop(
    platform_admin_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PR #191 跟进 #7/#9：孤儿目录巡检跳过在途 tenants.drop_database，且删目录均经线程池执行。"""
    storage_root = tmp_path / "files_pack4"
    storage_root.mkdir(parents=True, exist_ok=True)

    with (
        temporary_platform_database(platform_admin_url) as (_db_name, db_url),
        bind_migration_database_url(db_url),
    ):
        import_task_modules()

        async def _run() -> None:
            loop_thread_id = threading.get_ident()
            observed_purge_threads: list[tuple[str, int]] = []
            real_purge = files_service.purge_deleted_tenant_storage_dirs

            def _tracked_purge(root: Path, *, tenant_id: UUID) -> tuple[bool, bool]:
                observed_purge_threads.append((str(tenant_id), threading.get_ident()))
                return real_purge(root, tenant_id=tenant_id)

            monkeypatch.setattr(files_service, "purge_deleted_tenant_storage_dirs", _tracked_purge)

            engine = create_platform_engine(db_url)
            factory = create_platform_session_factory(engine)
            store = ConfigStore(
                platform_engine=engine,
                secret_box=SecretBox(generate_encryption_key()),
            )
            admin_sync_engine = create_engine(platform_admin_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
            db_to_clean: list[str] = []
            try:
                actor_id = uuid4()
                t_deferred_id = uuid4()
                t_deferred_code = f"pk4d{uuid4().hex[:6]}"
                t_deferred_db = tenant_database_name(t_deferred_code)
                t_sync_id = uuid4()
                t_sync_code = f"pk4s{uuid4().hex[:6]}"
                t_sync_db = tenant_database_name(t_sync_code)
                db_to_clean.extend([t_deferred_db, t_sync_db])
                now = datetime.now(UTC)

                async with factory() as s, s.begin():
                    plan = Plan(
                        id=uuid4(),
                        code=f"pk4_plan_{uuid4().hex[:4]}",
                        name="Pack4套餐",
                        permission_codes=list(list_permission_codes(scope=PermissionScope.TENANT)),
                        max_users=20,
                        storage_quota_gb=10,
                    )
                    actor = PlatformAccount(
                        id=actor_id,
                        username=f"pk4_adm_{uuid4().hex[:6]}",
                        display_name="Pack4管理员",
                        email=f"pk4_{uuid4().hex[:6]}@example.com",
                        password_hash=hash_password(GOLDEN_ACCOUNT_PASSWORD),
                        password_change_required=False,
                    )
                    s.add_all([plan, actor])
                    await s.flush()
                    s.add(PlatformAdmin(account_id=actor_id, status=PlatformAdminStatus.ENABLED))
                    s.add_all(
                        [
                            Tenant(
                                id=t_deferred_id,
                                code=t_deferred_code,
                                name="在途异步删库租户",
                                plan_id=plan.id,
                                database_name=t_deferred_db,
                                lifecycle_status=TenantLifecycleStatus.DISABLED,
                                ready_at=now - timedelta(days=5),
                                initiated_by_account_id=actor_id,
                            ),
                            Tenant(
                                id=t_sync_id,
                                code=t_sync_code,
                                name="同步删库线程池验证租户",
                                plan_id=plan.id,
                                database_name=t_sync_db,
                                lifecycle_status=TenantLifecycleStatus.DISABLED,
                                ready_at=now - timedelta(days=5),
                                initiated_by_account_id=actor_id,
                            ),
                        ]
                    )

                for tid, tcode, tdb in (
                    (t_deferred_id, t_deferred_code, t_deferred_db),
                    (t_sync_id, t_sync_code, t_sync_db),
                ):
                    await create_tenant_database(
                        db_url,
                        tenant_id=tid,
                        tenant_code=tcode,
                        database_name=tdb,
                        platform_url=db_url,
                    )

                def _seed_aged_dirs(tid: UUID) -> tuple[Path, Path]:
                    main_dir = storage_root / "tenants" / str(tid)
                    f1 = main_dir / "export" / "old.xlsx"
                    f1.parent.mkdir(parents=True, exist_ok=True)
                    f1.write_bytes(b"payload")
                    pend_dir = storage_root / "pending_cleanup" / "tenants" / str(tid)
                    f2 = pend_dir / "run1" / "old.bin"
                    f2.parent.mkdir(parents=True, exist_ok=True)
                    f2.write_bytes(b"pending")
                    old_ts = (now - timedelta(hours=36)).timestamp()
                    os.utime(main_dir, (old_ts, old_ts))
                    os.utime(pend_dir, (old_ts, old_ts))
                    return main_dir, pend_dir

                def_main, def_pend = _seed_aged_dirs(t_deferred_id)
                sync_main, sync_pend = _seed_aged_dirs(t_sync_id)
                true_orphan_id = uuid4()
                orphan_main, orphan_pend = _seed_aged_dirs(true_orphan_id)

                # 1) Web 无迁移凭据删除 t_deferred_id -> tenants 行已删、tenants.drop_database 入队（queued / todo）
                approval_deferred = uuid4()
                with bind_migration_database_url(None):
                    async with factory() as s, s.begin():
                        res_def = await delete_tenant_execute(
                            s,
                            tenant_id=t_deferred_id,
                            approval_id=approval_deferred,
                            actor_type=AuditActorType.ACCOUNT,
                            actor_account_id=actor_id,
                            now=now,
                            migration_database_url=None,
                        )
                        assert res_def["database_drop_mode"] == "deferred_worker"

                # 此时运行每日平台留存：真正无在途任务的 36h 孤儿目录被清理，在途删库租户目录跳过保留
                await store.load_platform_snapshot()
                with bind_config_store(store):
                    ret_before_worker = await run_platform_audit_retention(
                        factory,
                        storage_root=storage_root,
                        now=now,
                    )
                assert ret_before_worker.orphan_tenant_dirs_deleted == 2
                assert not orphan_main.exists()
                assert not orphan_pend.exists()
                assert def_main.is_dir()
                assert def_pend.is_dir()

                # 2) Worker 执行 execute_tenant_database_drop -> 物理删库后在工作线程递归删目录
                await execute_tenant_database_drop(
                    payload=TenantDropDatabasePayload(
                        target_tenant_id=t_deferred_id,
                        tenant_code=t_deferred_code,
                        database_name=t_deferred_db,
                        approval_id=approval_deferred,
                    ),
                    platform_session_factory=factory,
                    storage_root=storage_root,
                    migration_database_url=db_url,
                )
                assert not def_main.exists()
                assert not def_pend.exists()

                # 3) 同步删库提交后显式调用 purge_deleted_tenant_storage，同样在工作线程递归删目录
                async with factory() as s, s.begin():
                    res_sync = await delete_tenant_execute(
                        s,
                        tenant_id=t_sync_id,
                        approval_id=uuid4(),
                        actor_type=AuditActorType.ACCOUNT,
                        actor_account_id=actor_id,
                        now=now,
                        migration_database_url=db_url,
                    )
                    assert res_sync["database_drop_mode"] == "immediate"
                assert sync_main.exists()
                await purge_deleted_tenant_storage(storage_root=storage_root, tenant_id=t_sync_id)
                assert not sync_main.exists()
                assert not sync_pend.exists()

                assert [tid for tid, _ in observed_purge_threads] == [str(t_deferred_id), str(t_sync_id)]
                for _tid, worker_tid in observed_purge_threads:
                    assert worker_tid != loop_thread_id
            finally:
                await engine.dispose()
                with admin_sync_engine.connect() as conn:
                    for db_name in db_to_clean:
                        conn.execute(text(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)'))
                admin_sync_engine.dispose()

        asyncio.run(_run())
