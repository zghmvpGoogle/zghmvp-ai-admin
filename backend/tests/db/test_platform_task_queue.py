"""S2-T3 平台队列底座真实 PostgreSQL 18 集成测试。"""

import asyncio
import os
import secrets
import subprocess
import sys
import time
from collections.abc import Coroutine
from typing import Literal
from uuid import UUID, uuid4

import pytest
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.platform.task_dispatches import TaskDispatch
from app.db.tenant.outbox import TenantOutbox
from app.tasks.app import create_procrastinate_app
from app.tasks.dispatch import DispatchStatus, TaskPayload, defer_platform_task, enqueue_tenant_task
from app.tasks.registry import NO_RETRY, TaskRegistry, TaskRetryPolicy, UnregisteredPayloadVersionError
from app.tasks.worker import check_worker_health
from tests.conftest import BACKEND_DIR, temporary_platform_database, temporary_tenant_database


class _EchoPayloadV1(TaskPayload):
    payload_version: Literal[1] = 1
    note: str


class _EchoPayloadV2(TaskPayload):
    payload_version: Literal[2] = 2
    note: str
    repeat: int


def _run_async[T](coro: Coroutine[object, object, T]) -> T:
    return asyncio.run(coro)


def test_defer_platform_task_commit_and_rollback_share_caller_transaction(platform_admin_url: str) -> None:
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):

        async def _exercise() -> None:
            engine = create_platform_engine(db_url)
            session_factory = create_platform_session_factory(engine)
            tenant_id = uuid4()
            rollback_op_id = uuid4()
            commit_op_id = uuid4()
            try:
                # 1. 调用方回滚：派发登记与队列任务必须同时消失
                async with session_factory() as session:
                    result = await defer_platform_task(
                        session,
                        "demo.echo",
                        _EchoPayloadV1(note="将被回滚"),
                        tenant_id=tenant_id,
                        business_op_id=rollback_op_id,
                    )
                    assert result.status is DispatchStatus.ENQUEUED
                    assert not result.already_exists
                    assert result.procrastinate_job_id is not None
                    assert result.procrastinate_job_id > 0
                    # 函数绝不自行提交，调用方仍处于活动事务中
                    assert session.in_transaction()
                    await session.rollback()

                async with session_factory() as verify_session:
                    dispatch_count = await verify_session.scalar(select(func.count()).select_from(TaskDispatch))
                    jobs_count = await verify_session.scalar(text("SELECT COUNT(*) FROM procrastinate_jobs"))
                    assert dispatch_count == 0
                    assert jobs_count == 0

                # 2. 调用方提交：派发登记与队列任务必须同时存在且 job_id 一致
                async with session_factory() as session:
                    result = await defer_platform_task(
                        session,
                        "demo.echo",
                        _EchoPayloadV1(note="正式提交"),
                        tenant_id=tenant_id,
                        business_op_id=commit_op_id,
                        lock=f"tenant:{tenant_id}",
                    )
                    assert result.status is DispatchStatus.ENQUEUED
                    assert result.procrastinate_job_id is not None
                    assert session.in_transaction()
                    await session.commit()

                async with session_factory() as verify_session:
                    dispatch_row = await verify_session.scalar(
                        select(TaskDispatch).where(TaskDispatch.business_op_id == commit_op_id)
                    )
                    assert dispatch_row is not None
                    assert dispatch_row.tenant_id == tenant_id
                    assert dispatch_row.task_name == "demo.echo"
                    assert dispatch_row.procrastinate_job_id == result.procrastinate_job_id

                    job_row = (
                        (
                            await verify_session.execute(
                                text(
                                    "SELECT id, queue_name, task_name, lock, args, status "
                                    "FROM procrastinate_jobs WHERE id = :job_id"
                                ),
                                {"job_id": result.procrastinate_job_id},
                            )
                        )
                        .mappings()
                        .one()
                    )
                    assert job_row["queue_name"] == "default"
                    assert job_row["task_name"] == "demo.echo"
                    assert job_row["lock"] == f"tenant:{tenant_id}"
                    assert job_row["args"] == {"payload_version": 1, "note": "正式提交"}
                    assert job_row["status"] == "todo"
            finally:
                await engine.dispose()

        _run_async(_exercise())


@pytest.mark.parametrize("use_tenant_id", [True, False])
def test_defer_platform_task_deduplicates_sequential_and_concurrent_calls(
    platform_admin_url: str, *, use_tenant_id: bool
) -> None:
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):

        async def _exercise() -> None:
            engine = create_platform_engine(db_url)
            session_factory = create_platform_session_factory(engine)
            tenant_id: UUID | None = uuid4() if use_tenant_id else None
            seq_op_id = uuid4()
            concurrent_op_id = uuid4()
            try:
                # 1. 顺序重复投递：第二次返回已存在且不重复入队
                async with session_factory() as session1:
                    first = await defer_platform_task(
                        session1,
                        "demo.echo",
                        _EchoPayloadV1(note="首次"),
                        tenant_id=tenant_id,
                        business_op_id=seq_op_id,
                    )
                    await session1.commit()
                async with session_factory() as session2:
                    second = await defer_platform_task(
                        session2,
                        "demo.echo",
                        _EchoPayloadV1(note="重复"),
                        tenant_id=tenant_id,
                        business_op_id=seq_op_id,
                    )
                    await session2.commit()

                assert first.status is DispatchStatus.ENQUEUED
                assert second.status is DispatchStatus.ALREADY_EXISTS
                assert second.already_exists is True
                assert second.procrastinate_job_id == first.procrastinate_job_id

                # 2. 两个并发事务同时投递同一去重键：仅一个入队，另一个返回已存在
                ready_barrier = asyncio.Barrier(2)

                async def _concurrent_worker(label: str) -> DispatchStatus:
                    async with session_factory() as session:
                        await ready_barrier.wait()
                        res = await defer_platform_task(
                            session,
                            "demo.echo",
                            _EchoPayloadV1(note=label),
                            tenant_id=tenant_id,
                            business_op_id=concurrent_op_id,
                        )
                        if res.status is DispatchStatus.ENQUEUED:
                            await asyncio.sleep(0.05)
                        await session.commit()
                        return res.status

                statuses = await asyncio.gather(_concurrent_worker("A"), _concurrent_worker("B"))
                assert sorted(status.value for status in statuses) == [
                    DispatchStatus.ALREADY_EXISTS.value,
                    DispatchStatus.ENQUEUED.value,
                ]

                async with session_factory() as verify_session:
                    dispatch_count = await verify_session.scalar(
                        select(func.count())
                        .select_from(TaskDispatch)
                        .where(TaskDispatch.business_op_id == concurrent_op_id)
                    )
                    jobs_count = await verify_session.scalar(text("SELECT COUNT(*) FROM procrastinate_jobs"))
                    assert dispatch_count == 1
                    assert jobs_count == 2  # seq_op_id 1 条 + concurrent_op_id 1 条
            finally:
                await engine.dispose()

        _run_async(_exercise())


def test_enqueue_tenant_task_writes_outbox_in_caller_transaction(platform_admin_url: str) -> None:
    with temporary_tenant_database(platform_admin_url) as (_db_name, tenant_db_url):

        async def _exercise() -> None:
            engine = create_async_engine(tenant_db_url, pool_pre_ping=True)
            session_factory = async_sessionmaker(engine, expire_on_commit=False)
            rollback_op_id = uuid4()
            commit_op_id = uuid4()
            try:
                # 回滚时不留发件箱行
                async with session_factory() as session:
                    enqueued = await enqueue_tenant_task(
                        session,
                        "announcements.fanout",
                        _EchoPayloadV1(note="租户回滚"),
                        business_op_id=rollback_op_id,
                    )
                    assert enqueued.outbox_id > 0
                    assert session.in_transaction()
                    await session.rollback()

                async with session_factory() as verify_session:
                    count = await verify_session.scalar(select(func.count()).select_from(TenantOutbox))
                    assert count == 0

                # 提交后保留一行；同一 business_op_id 重复写入被唯一键拒绝
                async with session_factory() as session:
                    enqueued = await enqueue_tenant_task(
                        session,
                        "announcements.fanout",
                        _EchoPayloadV1(note="租户提交"),
                        business_op_id=commit_op_id,
                    )
                    await session.commit()

                async with session_factory() as verify_session:
                    row = await verify_session.scalar(
                        select(TenantOutbox).where(TenantOutbox.business_op_id == commit_op_id)
                    )
                    assert row is not None
                    assert row.id == enqueued.outbox_id
                    assert row.task_name == "announcements.fanout"
                    assert row.payload == {"payload_version": 1, "note": "租户提交"}
                    assert row.relayed_at is None
                    assert row.attempt_count == 0

                async with session_factory() as dup_session:
                    with pytest.raises(IntegrityError):
                        await enqueue_tenant_task(
                            dup_session,
                            "announcements.fanout",
                            _EchoPayloadV1(note="重复写入"),
                            business_op_id=commit_op_id,
                        )
                    await dup_session.rollback()
            finally:
                await engine.dispose()

        _run_async(_exercise())


def test_procrastinate_worker_runs_versioned_tasks_no_retry_unknown_version_and_retries(
    platform_admin_url: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):

        async def _exercise() -> None:
            registry = TaskRegistry()
            executed: list[str] = []
            flaky_calls = 0

            async def _handle_echo(payload: TaskPayload) -> None:
                if isinstance(payload, _EchoPayloadV1):
                    executed.append(f"v1:{payload.note}")
                elif isinstance(payload, _EchoPayloadV2):
                    executed.append(f"v2:{payload.note}*{payload.repeat}")

            async def _handle_flaky(payload: TaskPayload) -> None:
                nonlocal flaky_calls
                assert isinstance(payload, _EchoPayloadV1)
                flaky_calls += 1
                if flaky_calls < 3:
                    raise RuntimeError("模拟临时故障")
                executed.append(f"flaky_ok:{payload.note}")

            echo_task = registry.register(
                name="test.echo",
                payload_models={1: _EchoPayloadV1, 2: _EchoPayloadV2},
                retry_policy=TaskRetryPolicy(max_retries=3, wait_seconds=0),
                handler=_handle_echo,
            )
            flaky_task = registry.register(
                name="test.flaky",
                payload_models={1: _EchoPayloadV1},
                retry_policy=TaskRetryPolicy(max_retries=2, wait_seconds=0),
                handler=_handle_flaky,
            )
            no_retry_task = registry.register(
                name="test.always_fail",
                payload_models={1: _EchoPayloadV1},
                retry_policy=NO_RETRY,
                handler=_always_fail,
            )

            engine = create_platform_engine(db_url)
            session_factory = create_platform_session_factory(engine)
            try:
                async with session_factory() as session:
                    j_v1 = await defer_platform_task(
                        session, echo_task, _EchoPayloadV1(note="一"), tenant_id=None, business_op_id=uuid4()
                    )
                    j_v2 = await defer_platform_task(
                        session, echo_task, _EchoPayloadV2(note="二", repeat=2), tenant_id=None, business_op_id=uuid4()
                    )
                    j_bad_ver = await defer_platform_task(
                        session,
                        echo_task,
                        {"payload_version": 99, "note": "未知版本"},
                        tenant_id=None,
                        business_op_id=uuid4(),
                    )
                    j_flaky = await defer_platform_task(
                        session, flaky_task, _EchoPayloadV1(note="恢复"), tenant_id=None, business_op_id=uuid4()
                    )
                    j_no_retry = await defer_platform_task(
                        session, no_retry_task, _EchoPayloadV1(note="即停"), tenant_id=None, business_op_id=uuid4()
                    )
                    await session.commit()

                # 先验证直接解析未登记版本的中文原因
                with pytest.raises(UnregisteredPayloadVersionError, match="未登记的参数结构版本 v99"):
                    echo_task.parse_payload({"payload_version": 99, "note": "未知版本"})

                # 使用 Procrastinate 官方异步连接器在测试内同步跑完队列（不替换内存实现）
                caplog.set_level("ERROR", logger="app.tasks.app")
                proc_app = create_procrastinate_app(db_url, registry=registry)
                async with proc_app.open_async():
                    for _ in range(4):
                        await proc_app.run_worker_async(
                            queues=["default"],
                            wait=False,
                            listen_notify=False,
                            install_signal_handlers=False,
                        )

                assert any("未登记的参数结构版本 v99" in rec.getMessage() for rec in caplog.records)

                assert "v1:一" in executed
                assert "v2:二*2" in executed
                assert "flaky_ok:恢复" in executed
                assert flaky_calls == 3

                async with session_factory() as verify_session:
                    rows = {
                        row["id"]: (row["status"], row["attempts"])
                        for row in (
                            await verify_session.execute(
                                text("SELECT id, status::text AS status, attempts FROM procrastinate_jobs")
                            )
                        ).mappings()
                    }
                    assert rows[j_v1.procrastinate_job_id] == ("succeeded", 1)
                    assert rows[j_v2.procrastinate_job_id] == ("succeeded", 1)
                    # 未登记参数结构版本：即使该任务声明了 max_retries=3，也必须直接 failed 且 attempts == 1（不重试）
                    assert rows[j_bad_ver.procrastinate_job_id] == ("failed", 1)
                    # 可重试任务：前 2 次失败后重试，第 3 次成功
                    assert rows[j_flaky.procrastinate_job_id] == ("succeeded", 3)
                    # NO_RETRY 任务：首轮失败即终态，attempts == 1
                    assert rows[j_no_retry.procrastinate_job_id] == ("failed", 1)
            finally:
                await engine.dispose()

        _run_async(_exercise())


async def _always_fail(_payload: TaskPayload) -> None:
    raise RuntimeError("强制失败")


def test_healthcheck_reports_unhealthy_without_heartbeat_and_healthy_when_worker_runs(
    platform_admin_url: str,
) -> None:
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        env = {
            **os.environ,
            "PLATFORM_DATABASE_URL": db_url,
            "TOKEN_SIGNING_KEY": secrets.token_hex(32),
            "APP_ENV": "test",
        }

        # 1. 无 worker 心跳：函数返回 ok=False，CLI 退出码非 0 且打印中文原因
        no_hb = _run_async(check_worker_health(db_url))
        assert no_hb.ok is False
        assert "无活跃 worker 心跳" in no_hb.message

        cli_fail = subprocess.run(
            [sys.executable, "-m", "app.tasks.worker", "healthcheck"],
            cwd=BACKEND_DIR,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert cli_fail.returncode != 0
        assert "无活跃 worker 心跳" in cli_fail.stderr

        # 2. 陈旧心跳（超过 30 秒）：同样视为不健康
        sync_engine = create_engine(db_url, poolclass=NullPool)
        try:
            with sync_engine.begin() as conn:
                conn.execute(
                    text("INSERT INTO procrastinate_workers (last_heartbeat) VALUES (NOW() - INTERVAL '60 seconds')")
                )
            stale_hb = _run_async(check_worker_health(db_url))
            assert stale_hb.ok is False
            assert "无活跃 worker 心跳" in stale_hb.message
        finally:
            sync_engine.dispose()

        # 3. 启动真实 worker 进程后，healthcheck CLI 退出码为 0
        worker_proc = subprocess.Popen(
            [sys.executable, "-m", "app.tasks.worker"],
            cwd=BACKEND_DIR,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.monotonic() + 10.0
            cli_ok: subprocess.CompletedProcess[str] | None = None
            while time.monotonic() < deadline:
                if worker_proc.poll() is not None:
                    out, err = worker_proc.communicate(timeout=2)
                    pytest.fail(f"worker 进程异常提前退出（code={worker_proc.returncode}）：stdout={out} stderr={err}")
                probe = subprocess.run(
                    [sys.executable, "-m", "app.tasks.worker", "healthcheck"],
                    cwd=BACKEND_DIR,
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if probe.returncode == 0:
                    cli_ok = probe
                    break
                time.sleep(0.2)

            assert cli_ok is not None, "等待 worker 注册心跳超时"
            assert cli_ok.returncode == 0
            assert "健康检查通过" in cli_ok.stdout
        finally:
            worker_proc.terminate()
            try:
                worker_proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                worker_proc.kill()
                worker_proc.wait(timeout=5)


def test_healthcheck_reports_missing_schema_and_unreachable_db(platform_admin_url: str) -> None:
    # 使用临时租户库模拟“可连但缺少 Procrastinate 结构”的数据库
    with temporary_tenant_database(platform_admin_url) as (_db_name, no_queue_db_url):
        missing = _run_async(check_worker_health(no_queue_db_url))
        assert missing.ok is False
        assert "缺少 Procrastinate" in missing.message

    # 不可达端口：返回中文失败原因且绝不泄露口令
    secret_pw = "super_secret_probe_pw"
    bad_url = f"postgresql+psycopg://postgres:{secret_pw}@127.0.0.1:1/postgres"
    unreachable = _run_async(check_worker_health(bad_url))
    assert unreachable.ok is False
    assert "无法连接" in unreachable.message
    assert secret_pw not in unreachable.message
