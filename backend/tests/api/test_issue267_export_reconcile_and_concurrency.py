"""#267 回归验收：COMMIT 结果不确定护盘、活 worker 保护、缺失作业行告警、并发名单统一与按租户分片领取锁。"""

import asyncio
import logging
import secrets
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from procrastinate.jobs import Status
from pydantic import SecretStr
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

from app.core.secret_box import generate_encryption_key
from app.core.settings import AppEnv, Settings
from app.db.platform.plans import Plan
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.platform.task_dispatches import TaskDispatch
from app.db.tenant.exports import ExportJob
from app.main import create_app
from app.modules.analysis.phase3_schedules_schemas import ANALYSIS_SCHEDULE_TASK_NAME
from app.modules.announcements.schemas import ANNOUNCEMENT_PUBLISH_TASK_NAME
from app.modules.exports import service as exports_service
from app.modules.exports.schemas import EXPORT_GENERATE_TASK_NAME
from app.modules.ops.schemas import OPS_HEALTH_SWEEP_TASK_NAME
from app.tasks.app import create_procrastinate_app, import_task_modules
from app.tasks.dispatch import defer_platform_task
from app.tasks.exports import reconcile_interrupted_exports
from app.tasks.outbox_relay import relay_all_ready_tenants_once, relay_tenant_outbox
from app.tasks.scheduler import TENANT_CONCURRENCY_LIMITED_TASKS, tenant_claim_lock_key
from app.tasks.worker import drain_queued_tasks_once
from app.tenancy import TenantEnginePool, dispose_all_tenant_engines, open_tenant_session
from tests.api.test_exports import _auth, _login_tenant, _parse_xlsx
from tests.conftest import temporary_platform_database
from tests.db.test_outbox_relay_and_tenant_tasks import _TEST_TASK_META, _random_tenant_code, _seed_tenant_row
from tests.fixtures.permission_matrix_sample import (
    GOLDEN_ACCOUNT_PASSWORD,
    build_golden_sample,
    cleanup_golden_sample,
)


def _make_settings(platform_url: str, signing_key: str, enc_key: str, storage_root: Path) -> Settings:
    return Settings(
        app_env=AppEnv.TEST,
        platform_database_url=SecretStr(platform_url),
        token_signing_key=SecretStr(signing_key),
        config_encryption_key=SecretStr(enc_key),
        file_storage_root=storage_root,
    )


@pytest.mark.parametrize("mode", ["committed_on_server", "rolled_back_on_server", "verify_unreachable"])
def test_commit_in_doubt_preserves_or_cleans_export_file_safely(
    platform_admin_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    mode: str,
) -> None:
    """验证 #267 第 1 项：COMMIT 期间断连按服务端真实提交状态护盘，绝不误删已提交文件，且日志不泄路径。"""
    with temporary_platform_database(platform_admin_url) as (_, url):
        sample = asyncio.run(build_golden_sample(url))
        tenant_id = sample.tenants["A"].tenant_id
        try:
            monkeypatch.setattr(exports_service, "get_export_sync_max_rows", lambda: 1)
            settings = _make_settings(url, secrets.token_hex(32), generate_encryption_key(), tmp_path)
            app = create_app(settings=settings)
            with TestClient(app, base_url="https://testserver") as client:
                token = _login_tenant(
                    client,
                    username=sample.tenants["A"].initial_admin_username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_id,
                )
                resp = client.post(
                    "/api/v1/tenant/users/exports", headers=_auth(token), json={"scope": "all_filtered", "query": {}}
                )
                assert resp.status_code == 202, resp.text
                export_id = UUID(resp.json()["export_id"])

                async def _exercise() -> None:
                    engine = create_platform_engine(url)
                    factory = create_platform_session_factory(engine)
                    pool = TenantEnginePool()
                    try:
                        import_task_modules()
                        await relay_tenant_outbox(tenant_id, factory, engine_pool=pool)

                        orig_commit = AsyncSession.commit
                        orig_connect = AsyncEngine.connect
                        injected = False

                        async def _flaky_commit(self: AsyncSession) -> None:
                            nonlocal injected
                            # 仅拦截生成完成（已写 ready）的那次租户库 commit
                            has_ready_job = any(
                                isinstance(obj, ExportJob) and obj.id == export_id and obj.status == "ready"
                                for obj in self.identity_map.values()
                            )
                            if not injected and has_ready_job:
                                injected = True
                                if mode in ("committed_on_server", "verify_unreachable"):
                                    # 服务端先真实提交，随后客户端收到连接中断
                                    await orig_commit(self)
                                    raise ConnectionError("模拟 COMMIT 响应阶段断连")
                                # 服务端未提交，先回滚再抛断连
                                await self.rollback()
                                raise ConnectionError("模拟 COMMIT 发送前断连")
                            await orig_commit(self)

                        def _broken_connect(self: AsyncEngine) -> AsyncConnection:
                            if injected and mode == "verify_unreachable":
                                raise ConnectionError("模拟复核连接不可达")
                            return orig_connect(self)

                        with (
                            caplog.at_level(logging.WARNING, logger="app.modules.exports.service"),
                            monkeypatch.context() as mp,
                        ):
                            mp.setattr(AsyncSession, "commit", _flaky_commit)
                            if mode == "verify_unreachable":
                                mp.setattr(AsyncEngine, "connect", _broken_connect)
                            await drain_queued_tasks_once(url, file_storage_root=tmp_path)

                        assert injected is True
                        files_on_disk = [f for f in tmp_path.rglob("*") if f.is_file()]
                        if mode in ("committed_on_server", "verify_unreachable"):
                            assert len(files_on_disk) == 1
                        else:
                            assert len(files_on_disk) == 0

                        # 确认日志绝不泄露物理文件路径
                        for rec in caplog.records:
                            assert str(tmp_path) not in rec.getMessage()

                        await relay_all_ready_tenants_once(factory, engine_pool=pool)
                        async with factory() as ps:
                            dispatch = (
                                await ps.execute(
                                    select(TaskDispatch).where(
                                        TaskDispatch.tenant_id == tenant_id,
                                        TaskDispatch.subject_id == str(export_id),
                                    )
                                )
                            ).scalar_one()
                            if mode in ("committed_on_server", "verify_unreachable"):
                                assert dispatch.status == "succeeded"
                            else:
                                assert dispatch.status == "failed"
                                assert dispatch.retryable
                    finally:
                        await pool.dispose_all()
                        await engine.dispose()

                asyncio.run(_exercise())
                if mode in ("committed_on_server", "verify_unreachable"):
                    dl = client.get(f"/api/v1/tenant/users/exports/{export_id}/file", headers=_auth(token))
                    assert dl.status_code == 200, dl.text
                    assert len(_parse_xlsx(dl.content)[-1]) == 9
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_reconcile_missing_job_row_logs_error_and_isolates_sibling_exports(
    platform_admin_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """验证 #267 第 2/3 项：活 worker 不被抢占；缺失 export_jobs 行明确抛错记录告警且不饿死同租户其余导出。"""
    with temporary_platform_database(platform_admin_url) as (_, url):
        sample = asyncio.run(build_golden_sample(url))
        tenant_id = sample.tenants["A"].tenant_id
        try:
            monkeypatch.setattr(exports_service, "get_export_sync_max_rows", lambda: 1)
            settings = _make_settings(url, secrets.token_hex(32), generate_encryption_key(), tmp_path)
            app = create_app(settings=settings)
            with TestClient(app, base_url="https://testserver") as client:
                token = _login_tenant(
                    client,
                    username=sample.tenants["A"].initial_admin_username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_id,
                )
                r1 = client.post(
                    "/api/v1/tenant/users/exports", headers=_auth(token), json={"scope": "all_filtered", "query": {}}
                )
                r2 = client.post(
                    "/api/v1/tenant/users/exports", headers=_auth(token), json={"scope": "all_filtered", "query": {}}
                )
                assert r1.status_code == 202
                assert r2.status_code == 202
                missing_export_id = UUID(r1.json()["export_id"])
                healthy_export_id = UUID(r2.json()["export_id"])

                async def _exercise() -> None:
                    engine = create_platform_engine(url)
                    factory = create_platform_session_factory(engine)
                    pool = TenantEnginePool()
                    try:
                        import_task_modules()
                        await relay_tenant_outbox(tenant_id, factory, engine_pool=pool)

                        # 制造一条缺失租户 export_jobs 行的异常派发，以及一条正常中断的导出
                        async with (
                            factory() as ps,
                            open_tenant_session(tenant_id, platform_session=ps, engine_pool=pool) as ts,
                        ):
                            j1 = await ts.get(ExportJob, missing_export_id)
                            j2 = await ts.get(ExportJob, healthy_export_id)
                            assert j1 is not None
                            assert j2 is not None
                            missing_op_id = j1.business_op_id
                            assert missing_op_id is not None
                            await ts.delete(j1)
                            j2.status = "running"
                            await ts.commit()

                            d1 = (
                                await ps.execute(
                                    select(TaskDispatch).where(
                                        TaskDispatch.tenant_id == tenant_id,
                                        TaskDispatch.subject_id == str(missing_export_id),
                                    )
                                )
                            ).scalar_one()
                            d2 = (
                                await ps.execute(
                                    select(TaskDispatch).where(
                                        TaskDispatch.tenant_id == tenant_id,
                                        TaskDispatch.subject_id == str(healthy_export_id),
                                    )
                                )
                            ).scalar_one()
                            d1.status = "running"
                            d2.status = "running"
                            await ps.execute(
                                text("UPDATE procrastinate_jobs SET status='failed' WHERE id IN (:a, :b)"),
                                {"a": d1.procrastinate_job_id, "b": d2.procrastinate_job_id},
                            )
                            await ps.commit()

                        # 直接调用 reconcile_export_job 必须 Fail-Fast 抛 RuntimeError 并记录 ERROR
                        with caplog.at_level(logging.ERROR):
                            async with (
                                factory() as ps,
                                open_tenant_session(tenant_id, platform_session=ps, engine_pool=pool) as ts,
                            ):
                                with pytest.raises(RuntimeError, match="缺少对应的租户导出作业记录"):
                                    await exports_service.reconcile_export_job(
                                        ps, ts, tenant_id=tenant_id, business_op_id=missing_op_id
                                    )

                        assert any(
                            rec.levelno >= logging.ERROR and "未找到对应的租户导出作业记录" in rec.getMessage()
                            for rec in caplog.records
                        )

                        # 批量对账遇到缺失行时记录 ERROR 且不阻断同租户另一条正常导出完成对账
                        caplog.clear()
                        with caplog.at_level(logging.ERROR):
                            await reconcile_interrupted_exports(tenant_id, factory, engine_pool=pool)

                        assert any(
                            rec.levelno >= logging.ERROR and "单条处理失败" in rec.getMessage()
                            for rec in caplog.records
                        )
                        async with factory() as ps:
                            d2_after = (
                                await ps.execute(
                                    select(TaskDispatch).where(
                                        TaskDispatch.tenant_id == tenant_id,
                                        TaskDispatch.subject_id == str(healthy_export_id),
                                    )
                                )
                            ).scalar_one()
                            assert d2_after.status == "failed"
                            assert d2_after.retryable
                    finally:
                        await pool.dispose_all()
                        await engine.dispose()

                asyncio.run(_exercise())
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_per_tenant_claim_lock_nonblocking_across_tenants_and_concurrency_scope(
    platform_admin_url: str,
) -> None:
    """验证 #267 第 4/5 项：正式导出与分析调度共享租户并发上限，非限额任务与跨租户领取互不阻塞。"""
    assert set(TENANT_CONCURRENCY_LIMITED_TASKS) == {EXPORT_GENERATE_TASK_NAME, ANALYSIS_SCHEDULE_TASK_NAME}

    with temporary_platform_database(platform_admin_url) as (_, url):

        async def _exercise() -> None:
            engine = create_platform_engine(url)
            factory = create_platform_session_factory(engine)
            tenant_a, tenant_b = uuid4(), uuid4()
            try:
                async with factory() as ps:
                    for tid in (tenant_a, tenant_b):
                        tenant = await _seed_tenant_row(ps, tenant_id=tid, code=_random_tenant_code("iso267"))
                        plan = await ps.get(Plan, tenant.plan_id)
                        assert plan is not None
                        plan.max_concurrent_tasks = 1
                        await ps.commit()

                    # 租户 A：1 条导出 + 1 条分析调度（共享 max_concurrent_tasks=1）+ 1 条轻量公告发布（不限额）
                    job_a_export = (
                        await defer_platform_task(
                            ps,
                            EXPORT_GENERATE_TASK_NAME,
                            {"payload_version": 1, "tenant_id": str(tenant_a), "export_id": str(uuid4())},
                            tenant_id=tenant_a,
                            business_op_id=uuid4(),
                            meta=_TEST_TASK_META,
                        )
                    ).procrastinate_job_id
                    job_a_sched = (
                        await defer_platform_task(
                            ps,
                            ANALYSIS_SCHEDULE_TASK_NAME,
                            {
                                "payload_version": 1,
                                "tenant_id": str(tenant_a),
                                "schedule_id": str(uuid4()),
                                "run_id": str(uuid4()),
                            },
                            tenant_id=tenant_a,
                            business_op_id=uuid4(),
                            meta=_TEST_TASK_META,
                        )
                    ).procrastinate_job_id
                    job_a_ann = (
                        await defer_platform_task(
                            ps,
                            ANNOUNCEMENT_PUBLISH_TASK_NAME,
                            {"payload_version": 1, "tenant_id": str(tenant_a), "version_id": str(uuid4())},
                            tenant_id=tenant_a,
                            business_op_id=uuid4(),
                            meta=_TEST_TASK_META,
                        )
                    ).procrastinate_job_id
                    # 租户 B：1 条导出（同 default 队列，验证即使租户 A 在队头且被持锁也不阻塞租户 B 与系统任务）
                    job_b_export = (
                        await defer_platform_task(
                            ps,
                            EXPORT_GENERATE_TASK_NAME,
                            {"payload_version": 1, "tenant_id": str(tenant_b), "export_id": str(uuid4())},
                            tenant_id=tenant_b,
                            business_op_id=uuid4(),
                            meta=_TEST_TASK_META,
                        )
                    ).procrastinate_job_id
                    # 系统运维任务（同 default 队列，无咨询锁直通）
                    job_sys = (
                        await defer_platform_task(
                            ps,
                            OPS_HEALTH_SWEEP_TASK_NAME,
                            {"payload_version": 1},
                            tenant_id=None,
                            business_op_id=uuid4(),
                            meta=_TEST_TASK_META,
                        )
                    ).procrastinate_job_id
                    await ps.commit()

                proc_app = create_procrastinate_app(url)
                async with proc_app.open_async():
                    jm = proc_app.job_manager
                    w1 = await jm.register_worker()
                    w2 = await jm.register_worker()

                    # 1. 外部会话人为持有租户 A 的单租户咨询锁，即使租户 A 排在 default 队头，
                    # 租户 B、轻量公告发布与系统维护任务仍零等待直接领出（无全局锁、无队头阻塞）
                    async with engine.connect() as lock_conn:
                        lock_key_a = tenant_claim_lock_key(str(tenant_a))
                        assert (
                            await lock_conn.scalar(text("SELECT pg_try_advisory_lock(:k)"), {"k": lock_key_a}) is True
                        )
                        try:
                            claimed_1 = await asyncio.wait_for(jm.fetch_job(["default"], w1), timeout=3.0)
                            claimed_2 = await asyncio.wait_for(jm.fetch_job(["default"], w2), timeout=3.0)
                            claimed_3 = await asyncio.wait_for(jm.fetch_job(["default"], w2), timeout=3.0)
                            assert {j.id for j in (claimed_1, claimed_2, claimed_3) if j is not None} == {
                                job_a_ann,
                                job_b_export,
                                job_sys,
                            }
                            for done_job in (claimed_1, claimed_2, claimed_3):
                                assert done_job is not None
                                await jm.finish_job(done_job, Status.SUCCEEDED, False)
                        finally:
                            await lock_conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": lock_key_a})

                    # 2. 释放锁后，验证租户 A 的导出与分析调度共享 max_concurrent_tasks=1，互不越额且支持排空后领取
                    j_first = await jm.fetch_job(["default"], w1)
                    assert j_first is not None
                    assert j_first.id == job_a_export

                    # 租户 A 已有 1 条导出在执行（上限=1），分析调度不得被领走
                    assert await jm.fetch_job(["default"], w2) is None

                    # 导出完成后，分析调度立刻可领出且 attempts 仍为 0
                    await jm.finish_job(j_first, Status.SUCCEEDED, False)
                    j_second = await jm.fetch_job(["default"], w2)
                    assert j_second is not None
                    assert j_second.id == job_a_sched
                    assert j_second.attempts == 0
                    await jm.finish_job(j_second, Status.SUCCEEDED, False)
            finally:
                await engine.dispose()

        asyncio.run(_exercise())
