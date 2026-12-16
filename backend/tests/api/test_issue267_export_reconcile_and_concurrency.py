"""#267 回归验收：COMMIT 结果不确定护盘、活 worker 保护、缺失作业行告警、并发名单统一与按租户分片领取锁。"""

import asyncio
import logging
import secrets
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient
from procrastinate import PsycopgConnector
from procrastinate.exceptions import UniqueViolation as ProcrastinateUniqueViolation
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


@pytest.mark.parametrize(
    "mode",
    ["committed_on_server", "rolled_back_on_server", "in_progress_on_server", "verify_unreachable"],
)
def test_commit_in_doubt_preserves_or_cleans_export_file_safely(
    platform_admin_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    mode: str,
) -> None:
    """验证 #267 第 1 项：COMMIT 断连按 pg_xact_status 护盘（仅 aborted 删盘，committed/in progress/不可达保留）。"""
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
                        orig_rollback = AsyncSession.rollback
                        orig_connect = AsyncEngine.connect
                        injected = False
                        in_progress_session: AsyncSession | None = None
                        in_progress_rollback_hits = 0

                        async def _flaky_commit(self: AsyncSession) -> None:
                            nonlocal injected, in_progress_session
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
                                if mode == "in_progress_on_server":
                                    # 服务端事务仍在提交中（pg_xact_status 真实返回 'in progress'），客户端先收到断连
                                    in_progress_session = self
                                    raise ConnectionError("模拟 COMMIT 仍在服务端执行期间客户端超时")
                                # 服务端未提交，先回滚再抛断连
                                await orig_rollback(self)
                                raise ConnectionError("模拟 COMMIT 发送前断连")
                            await orig_commit(self)

                        async def _flaky_rollback(self: AsyncSession) -> None:
                            nonlocal in_progress_rollback_hits
                            if mode == "in_progress_on_server" and self is in_progress_session:
                                in_progress_rollback_hits += 1
                                if in_progress_rollback_hits == 1:
                                    # 第一次由 _commit_export_with_file_guard 发起：模拟断开的套接字无法中止在途 COMMIT
                                    raise ConnectionError("模拟断连套接字无法发送回滚")
                                if in_progress_rollback_hits == 2:
                                    # 复核结束后模拟服务端慢 COMMIT 最终落库成功
                                    await orig_commit(self)
                                    return
                            await orig_rollback(self)

                        def _broken_connect(self: AsyncEngine) -> AsyncConnection:
                            if injected and mode == "verify_unreachable":
                                raise ConnectionError("模拟复核连接不可达")
                            return orig_connect(self)

                        with (
                            caplog.at_level(logging.WARNING, logger="app.modules.exports.service"),
                            monkeypatch.context() as mp,
                        ):
                            mp.setattr(AsyncSession, "commit", _flaky_commit)
                            if mode == "in_progress_on_server":
                                mp.setattr(AsyncSession, "rollback", _flaky_rollback)
                            if mode == "verify_unreachable":
                                mp.setattr(AsyncEngine, "connect", _broken_connect)
                            await drain_queued_tasks_once(url, file_storage_root=tmp_path)

                        assert injected is True
                        files_on_disk = [f for f in tmp_path.rglob("*") if f.is_file()]
                        if mode in ("committed_on_server", "in_progress_on_server", "verify_unreachable"):
                            assert len(files_on_disk) == 1
                        else:
                            assert len(files_on_disk) == 0

                        if mode == "in_progress_on_server":
                            assert any(
                                "导出提交事务状态未最终确定" in rec.getMessage()
                                and getattr(rec, "xact_status", None) == "in progress"
                                for rec in caplog.records
                            )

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
                            if mode in ("committed_on_server", "in_progress_on_server", "verify_unreachable"):
                                assert dispatch.status == "succeeded"
                            else:
                                assert dispatch.status == "failed"
                                assert dispatch.retryable
                    finally:
                        await pool.dispose_all()
                        await engine.dispose()

                asyncio.run(_exercise())
                if mode in ("committed_on_server", "in_progress_on_server", "verify_unreachable"):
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


def test_fetch_job_handles_procrastinate_lock_unique_violation_and_fails_fast_on_other_constraints(
    platform_admin_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 PR #373 阻塞 1：真实 LOCK_CONSTRAINT 冲突跳过不崩 worker，非锁约束仍 Fail-Fast。"""
    with temporary_platform_database(platform_admin_url) as (_, url):

        async def _exercise() -> None:
            engine = create_platform_engine(url)
            factory = create_platform_session_factory(engine)
            tenant_id = uuid4()
            try:
                async with factory() as ps:
                    tenant = await _seed_tenant_row(ps, tenant_id=tenant_id, code=_random_tenant_code("uv267"))
                    plan = await ps.get(Plan, tenant.plan_id)
                    assert plan is not None
                    plan.max_concurrent_tasks = 1
                    await ps.commit()

                    # 构造非限额同锁冲突组（ops:health_sweep）+ 可领后备非限额作业
                    j_unlim_busy = await ps.scalar(
                        text(
                            "INSERT INTO procrastinate_jobs (queue_name, task_name, lock, status, priority) "
                            "VALUES ('default', :task, 'ops:lock_conflict', 'doing', 100) RETURNING id"
                        ),
                        {"task": OPS_HEALTH_SWEEP_TASK_NAME},
                    )
                    j_unlim_conflict = await ps.scalar(
                        text(
                            "INSERT INTO procrastinate_jobs (queue_name, task_name, lock, status, priority) "
                            "VALUES ('default', :task, 'ops:lock_conflict', 'todo', 100) RETURNING id"
                        ),
                        {"task": OPS_HEALTH_SWEEP_TASK_NAME},
                    )
                    j_unlim_fallback = await ps.scalar(
                        text(
                            "INSERT INTO procrastinate_jobs (queue_name, task_name, lock, status, priority) "
                            "VALUES ('default', :task, 'ops:lock_free', 'todo', 50) RETURNING id"
                        ),
                        {"task": OPS_HEALTH_SWEEP_TASK_NAME},
                    )
                    # 构造限额同锁冲突组 + 同租户可领后备限额作业
                    j_lim_busy = await ps.scalar(
                        text(
                            "INSERT INTO procrastinate_jobs (queue_name, task_name, lock, status, priority, args) "
                            "VALUES ('default', :task, 'exp:lock_conflict', 'doing', 40, CAST(:args AS jsonb)) "
                            "RETURNING id"
                        ),
                        {
                            "task": EXPORT_GENERATE_TASK_NAME,
                            "args": f'{{"payload_version":1,"tenant_id":"{tenant_id}","export_id":"{uuid4()}"}}',
                        },
                    )
                    j_lim_conflict = await ps.scalar(
                        text(
                            "INSERT INTO procrastinate_jobs (queue_name, task_name, lock, status, priority, args) "
                            "VALUES ('default', :task, 'exp:lock_conflict', 'todo', 40, CAST(:args AS jsonb)) "
                            "RETURNING id"
                        ),
                        {
                            "task": EXPORT_GENERATE_TASK_NAME,
                            "args": f'{{"payload_version":1,"tenant_id":"{tenant_id}","export_id":"{uuid4()}"}}',
                        },
                    )
                    j_lim_fallback = await ps.scalar(
                        text(
                            "INSERT INTO procrastinate_jobs (queue_name, task_name, lock, status, priority, args) "
                            "VALUES ('default', :task, 'exp:lock_free', 'todo', 10, CAST(:args AS jsonb)) RETURNING id"
                        ),
                        {
                            "task": EXPORT_GENERATE_TASK_NAME,
                            "args": f'{{"payload_version":1,"tenant_id":"{tenant_id}","export_id":"{uuid4()}"}}',
                        },
                    )
                    assert all(
                        x is not None
                        for x in (
                            j_unlim_busy,
                            j_unlim_conflict,
                            j_unlim_fallback,
                            j_lim_busy,
                            j_lim_conflict,
                            j_lim_fallback,
                        )
                    )
                    await ps.commit()

                proc_app = create_procrastinate_app(url)
                async with proc_app.open_async():
                    jm = proc_app.job_manager
                    w1 = await jm.register_worker()
                    orig_exec = PsycopgConnector.execute_query_all_async_with_connection

                    # 1. 非限额直通路径：制造真实 PG18 procrastinate_jobs_lock_idx_v1 冲突，验证跳过冲突锁并领出后备作业
                    unlim_injected = False

                    async def _inject_real_unlim_lock_collision(
                        self: PsycopgConnector,
                        connection: psycopg.AsyncConnection[Any],
                        query: str,
                        **arguments: object,
                    ) -> list[dict[str, Any]]:
                        nonlocal unlim_injected
                        if not unlim_injected and "WHERE j.id = %(job_id)s" in query:
                            unlim_injected = True
                            # 在同一连接器包装路径下直执行触发真实 PG18 procrastinate_jobs_lock_idx_v1 唯一冲突
                            return await orig_exec(
                                self,
                                connection,
                                query=(
                                    "UPDATE procrastinate_jobs SET status = 'doing', worker_id = %(worker_id)s "
                                    "WHERE id = %(conflict_id)s RETURNING *"
                                ),
                                worker_id=arguments["worker_id"],
                                conflict_id=j_unlim_conflict,
                            )
                        return await orig_exec(self, connection, query=query, **arguments)

                    with monkeypatch.context() as mp:
                        mp.setattr(
                            PsycopgConnector,
                            "execute_query_all_async_with_connection",
                            _inject_real_unlim_lock_collision,
                        )
                        # 首次命中真实 LOCK_CONSTRAINT 冲突后跳过冲突锁，再继续领出下一条可领作业
                        claimed_unlim = await jm.fetch_job(["default"], w1)
                    assert unlim_injected is True
                    assert claimed_unlim is not None
                    assert claimed_unlim.id == j_lim_fallback
                    await jm.finish_job(claimed_unlim, Status.SUCCEEDED, False)

                    # 2. 限额路径：制造真实 PG18 procrastinate_jobs_lock_idx_v1 冲突，验证跳过冲突锁并领出后备限额作业
                    async with factory() as ps:
                        j_lim_second_fallback = await ps.scalar(
                            text(
                                "INSERT INTO procrastinate_jobs (queue_name, task_name, lock, status, priority, args) "
                                "VALUES ('default', :task, 'exp:lock_free_2', 'todo', 5, CAST(:args AS jsonb)) "
                                "RETURNING id"
                            ),
                            {
                                "task": EXPORT_GENERATE_TASK_NAME,
                                "args": f'{{"payload_version":1,"tenant_id":"{tenant_id}","export_id":"{uuid4()}"}}',
                            },
                        )
                        j_lim_first_probe = await ps.scalar(
                            text(
                                "INSERT INTO procrastinate_jobs (queue_name, task_name, lock, status, priority, args) "
                                "VALUES ('default', :task, 'exp:lock_probe', 'todo', 30, CAST(:args AS jsonb)) "
                                "RETURNING id"
                            ),
                            {
                                "task": EXPORT_GENERATE_TASK_NAME,
                                "args": f'{{"payload_version":1,"tenant_id":"{tenant_id}","export_id":"{uuid4()}"}}',
                            },
                        )
                        # 先把 j_unlim_fallback 标为 succeeded，确保 _PEEK_CANDIDATE 立即命中限额作业
                        await ps.execute(
                            text("UPDATE procrastinate_jobs SET status = 'succeeded' WHERE id = :id"),
                            {"id": j_unlim_fallback},
                        )
                        await ps.commit()
                    assert j_lim_first_probe is not None
                    assert j_lim_second_fallback is not None

                    lim_injected = False

                    async def _inject_real_lim_lock_collision(
                        self: PsycopgConnector,
                        connection: psycopg.AsyncConnection[Any],
                        query: str,
                        **arguments: object,
                    ) -> list[dict[str, Any]]:
                        nonlocal lim_injected
                        if (
                            not lim_injected
                            and "AND j.args->>'tenant_id' = %(tenant_id)s" in query
                            and "UPDATE procrastinate_jobs" in query
                        ):
                            lim_injected = True
                            return await orig_exec(
                                self,
                                connection,
                                query=(
                                    "UPDATE procrastinate_jobs SET status = 'doing', worker_id = %(worker_id)s "
                                    "WHERE id = %(conflict_id)s RETURNING *"
                                ),
                                worker_id=arguments["worker_id"],
                                conflict_id=j_lim_conflict,
                            )
                        return await orig_exec(self, connection, query=query, **arguments)

                    with monkeypatch.context() as mp:
                        mp.setattr(
                            PsycopgConnector,
                            "execute_query_all_async_with_connection",
                            _inject_real_lim_lock_collision,
                        )
                        claimed_lim = await jm.fetch_job(["default"], w1)
                    assert lim_injected is True
                    assert claimed_lim is not None
                    assert claimed_lim.id == j_lim_second_fallback
                    # 已占用租户 max_concurrent_tasks=1，确认未越过并发上限
                    assert await jm.fetch_job(["default"], w1) is None
                    await jm.finish_job(claimed_lim, Status.SUCCEEDED, False)

                    # 3. Fail-Fast 反例：非 LOCK_CONSTRAINT 的 UniqueViolation 必须原样抛出，绝不吞掉
                    async def _inject_non_lock_unique_violation(
                        self: PsycopgConnector,
                        connection: psycopg.AsyncConnection[Any],
                        query: str,
                        **arguments: object,
                    ) -> list[dict[str, Any]]:
                        if "UPDATE procrastinate_jobs" in query:
                            raise ProcrastinateUniqueViolation("unexpected", constraint_name="other_unique_constraint")
                        return await orig_exec(self, connection, query=query, **arguments)

                    with monkeypatch.context() as mp:
                        mp.setattr(
                            PsycopgConnector,
                            "execute_query_all_async_with_connection",
                            _inject_non_lock_unique_violation,
                        )
                        with pytest.raises(ProcrastinateUniqueViolation) as exc_info:
                            await jm.fetch_job(["default"], w1)
                    assert exc_info.value.constraint_name == "other_unique_constraint"
            finally:
                await engine.dispose()

        asyncio.run(_exercise())


def test_periodic_stalled_worker_prune_recovers_dead_worker_without_preempting_jitter(
    platform_admin_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 PR #373 阻塞 2：不依赖 worker 重启，300s 周期清理死 worker 并自动回收 doing 导出且保留活 worker。"""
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

                        async with (
                            factory() as ps,
                            open_tenant_session(tenant_id, platform_session=ps, engine_pool=pool) as ts,
                        ):
                            job = await ts.get(ExportJob, export_id)
                            assert job is not None
                            job.status = "running"
                            await ts.commit()

                            dispatch = (
                                await ps.execute(
                                    select(TaskDispatch).where(
                                        TaskDispatch.tenant_id == tenant_id,
                                        TaskDispatch.subject_id == str(export_id),
                                    )
                                )
                            ).scalar_one()
                            dispatch.status = "running"
                            alive_wid = await ps.scalar(text("SELECT procrastinate_register_worker_v1()"))
                            dead_wid = await ps.scalar(text("SELECT procrastinate_register_worker_v1()"))
                            assert alive_wid is not None
                            assert dead_wid is not None
                            job_id = dispatch.procrastinate_job_id
                            await ps.execute(
                                text("UPDATE procrastinate_jobs SET status = 'doing', worker_id = :w WHERE id = :j"),
                                {"w": dead_wid, "j": job_id},
                            )
                            # 先模拟 150 秒心跳抖动（< 300s 保守阈值）
                            await ps.execute(
                                text(
                                    "UPDATE procrastinate_workers SET last_heartbeat = now() - interval '150 seconds' "
                                    "WHERE id = :w"
                                ),
                                {"w": dead_wid},
                            )
                            await ps.commit()

                        # 1. 心跳抖动期：不得清理 worker，也不得误回收 doing 导出
                        await relay_all_ready_tenants_once(factory, engine_pool=pool)
                        async with factory() as ps:
                            assert (
                                await ps.scalar(
                                    text("SELECT COUNT(*) FROM procrastinate_workers WHERE id IN (:a, :d)"),
                                    {"a": alive_wid, "d": dead_wid},
                                )
                                == 2
                            )
                            dispatch_mid = (
                                await ps.execute(
                                    select(TaskDispatch).where(
                                        TaskDispatch.tenant_id == tenant_id,
                                        TaskDispatch.subject_id == str(export_id),
                                    )
                                )
                            ).scalar_one()
                            assert dispatch_mid.status == "running"
                            assert (
                                await ps.scalar(
                                    text("SELECT status FROM procrastinate_jobs WHERE id = :j"),
                                    {"j": job_id},
                                )
                                == "doing"
                            )

                        # 2. 模拟进程已死超过 300 秒且无新 worker 重启：下一轮转交自动清理死 worker 并完成导出对账
                        async with factory() as ps, ps.begin():
                            await ps.execute(
                                text(
                                    "UPDATE procrastinate_workers SET last_heartbeat = now() - interval '305 seconds' "
                                    "WHERE id = :w"
                                ),
                                {"w": dead_wid},
                            )

                        await relay_all_ready_tenants_once(factory, engine_pool=pool)
                        async with (
                            factory() as ps,
                            open_tenant_session(tenant_id, platform_session=ps, engine_pool=pool) as ts,
                        ):
                            # 活 worker 完好，死 worker 已被清理
                            assert (
                                await ps.scalar(
                                    text("SELECT COUNT(*) FROM procrastinate_workers WHERE id = :a"),
                                    {"a": alive_wid},
                                )
                                == 1
                            )
                            assert (
                                await ps.scalar(
                                    text("SELECT COUNT(*) FROM procrastinate_workers WHERE id = :d"),
                                    {"d": dead_wid},
                                )
                                == 0
                            )
                            dispatch_after = (
                                await ps.execute(
                                    select(TaskDispatch).where(
                                        TaskDispatch.tenant_id == tenant_id,
                                        TaskDispatch.subject_id == str(export_id),
                                    )
                                )
                            ).scalar_one()
                            assert dispatch_after.status == "failed"
                            assert dispatch_after.retryable is True
                            assert (
                                await ps.scalar(
                                    text("SELECT status FROM procrastinate_jobs WHERE id = :j"),
                                    {"j": job_id},
                                )
                                == "failed"
                            )
                            job_after = await ts.get(ExportJob, export_id)
                            assert job_after is not None
                            assert job_after.status == "failed"
                    finally:
                        await pool.dispose_all()
                        await engine.dispose()

                asyncio.run(_exercise())
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))
