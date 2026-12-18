"""平台队列底座真实 PostgreSQL 18 集成测试。"""

import asyncio
import json
import os
import secrets
import subprocess
import sys
import time
from collections.abc import Coroutine
from datetime import datetime
from typing import Literal
from uuid import UUID, uuid4

import pytest
from procrastinate.jobs import JobDeferrer
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.secret_box import generate_encryption_key
from app.db.platform.plans import Plan
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.platform.task_dispatches import TaskDispatch
from app.db.tenant.outbox import TenantOutbox
from app.tasks.app import create_procrastinate_app
from app.tasks.dispatch import DispatchStatus, TaskCenterMeta, TaskPayload, defer_platform_task, enqueue_tenant_task
from app.tasks.registry import NO_RETRY, TaskRegistry, TaskRetryPolicy, UnregisteredPayloadVersionError
from app.tasks.worker import check_worker_health
from tests.conftest import BACKEND_DIR, temporary_platform_database, temporary_tenant_database

_TEST_TASK_META = TaskCenterMeta(
    kind="exports.generate",
    title="测试队列任务",
)


class _EchoPayloadV1(TaskPayload):
    payload_version: Literal[1] = 1
    note: str


class _EchoPayloadV2(TaskPayload):
    payload_version: Literal[2] = 2
    note: str
    repeat: int


class _ContextFieldPayloadV1(TaskPayload):
    payload_version: Literal[1] = 1
    context: str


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
                        meta=_TEST_TASK_META,
                    )
                    assert result.status is DispatchStatus.ENQUEUED
                    assert not result.already_exists
                    assert result.procrastinate_job_id is not None
                    assert result.procrastinate_job_id > 0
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
                        meta=_TEST_TASK_META,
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


def test_defer_platform_task_savepoint_and_prevalidation_prevent_orphan_dispatch(
    platform_admin_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):

        async def _exercise() -> None:
            engine = create_platform_engine(db_url)
            session_factory = create_platform_session_factory(engine)
            tenant_id = uuid4()
            op_id = uuid4()
            try:
                async with session_factory() as session:
                    # 外层事务先写一条独立业务数据（套餐记录）
                    plan = Plan(code="outer_tx_plan", name="外层事务保留套餐")
                    session.add(plan)
                    await session.flush()

                    # 1. 非法 lock_mode 与无时区 schedule_at 均在前置校验被拒，不留孤儿行且不破坏外层事务
                    with pytest.raises(ValueError, match="lock_mode"):
                        await defer_platform_task(
                            session,
                            "demo.echo",
                            _EchoPayloadV1(note="非法锁模式"),
                            tenant_id=tenant_id,
                            business_op_id=op_id,
                            lock_mode="invalid_mode",
                            meta=_TEST_TASK_META,
                        )

                    with pytest.raises(ValueError, match="时区"):
                        await defer_platform_task(
                            session,
                            "demo.echo",
                            _EchoPayloadV1(note="无时区时间"),
                            tenant_id=tenant_id,
                            business_op_id=op_id,
                            schedule_at=datetime(2026, 12, 4, 12, 0),
                            meta=_TEST_TASK_META,
                        )

                    # 2. 模拟插入 task_dispatches 后 defer_async 抛出异常：SAVEPOINT 回滚，绝不残留空 job_id 孤儿行
                    async def _boom(self: JobDeferrer, **_kwargs: object) -> int:
                        _ = self
                        raise RuntimeError("模拟入队失败")

                    with monkeypatch.context() as patch_ctx:
                        patch_ctx.setattr(JobDeferrer, "defer_async", _boom)
                        with pytest.raises(RuntimeError, match="模拟入队失败"):
                            await defer_platform_task(
                                session,
                                "demo.echo",
                                _EchoPayloadV1(note="子事务回滚"),
                                tenant_id=tenant_id,
                                business_op_id=op_id,
                                meta=_TEST_TASK_META,
                            )

                    orphan_count = await session.scalar(select(func.count()).select_from(TaskDispatch))
                    assert orphan_count == 0

                    # 3. 同一外层事务以同一 (tenant_id, business_op_id) 正确重投并提交
                    res = await defer_platform_task(
                        session,
                        "demo.echo",
                        _EchoPayloadV1(note="正确重投"),
                        tenant_id=tenant_id,
                        business_op_id=op_id,
                        meta=_TEST_TASK_META,
                    )
                    assert res.status is DispatchStatus.ENQUEUED
                    assert res.procrastinate_job_id is not None
                    await session.commit()

                # 4. 越界 int4 priority 与不可 JSON 序列化 Mapping：对新键与已存在键均在访问数据库前直接报 ValueError
                async with session_factory() as validate_session:
                    for candidate_op_id in (uuid4(), op_id):
                        for bad_priority in (2**31, -(2**31) - 1):
                            with pytest.raises(ValueError, match="int4"):
                                await defer_platform_task(
                                    validate_session,
                                    "demo.echo",
                                    _EchoPayloadV1(note="越界优先级"),
                                    tenant_id=tenant_id,
                                    business_op_id=candidate_op_id,
                                    priority=bad_priority,
                                    meta=_TEST_TASK_META,
                                )
                        for bad_mapping in (
                            {"payload_version": 1, "bad": object()},
                            {"payload_version": 1, "bad": float("nan")},
                            {"payload_version": 1, "bad": float("inf")},
                        ):
                            with pytest.raises(ValueError, match="JSON"):
                                await defer_platform_task(
                                    validate_session,
                                    "demo.echo",
                                    bad_mapping,
                                    tenant_id=tenant_id,
                                    business_op_id=candidate_op_id,
                                    meta=_TEST_TASK_META,
                                )
                    await validate_session.rollback()

                async with session_factory() as verify_session:
                    kept_plan = await verify_session.scalar(select(Plan).where(Plan.code == "outer_tx_plan"))
                    assert kept_plan is not None
                    dispatches = (await verify_session.scalars(select(TaskDispatch))).all()
                    assert len(dispatches) == 1
                    assert dispatches[0].business_op_id == op_id
                    assert dispatches[0].procrastinate_job_id is not None
                    job_ids = (await verify_session.scalars(text("SELECT id FROM procrastinate_jobs"))).all()
                    assert job_ids == [dispatches[0].procrastinate_job_id]
            finally:
                await engine.dispose()

        _run_async(_exercise())


def test_defer_platform_task_rejects_non_default_or_empty_queue_before_db_write(platform_admin_url: str) -> None:
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):

        async def _exercise() -> None:
            engine = create_platform_engine(db_url)
            session_factory = create_platform_session_factory(engine)
            tenant_id = uuid4()
            op_id = uuid4()
            try:
                async with session_factory() as session:
                    for bad_queue in ("other", ""):
                        with pytest.raises(ValueError, match="仅允许使用 'default' 队列"):
                            await defer_platform_task(
                                session,
                                "demo.echo",
                                _EchoPayloadV1(note="非法队列"),
                                tenant_id=tenant_id,
                                business_op_id=op_id,
                                queue=bad_queue,
                                meta=_TEST_TASK_META,
                            )

                    # 拒绝发生在写库前，同一去重键随后以 default 可正常入队
                    assert await session.scalar(select(func.count()).select_from(TaskDispatch)) == 0
                    res = await defer_platform_task(
                        session,
                        "demo.echo",
                        _EchoPayloadV1(note="默认队列"),
                        tenant_id=tenant_id,
                        business_op_id=op_id,
                        queue="default",
                        meta=_TEST_TASK_META,
                    )
                    assert res.status is DispatchStatus.ENQUEUED
                    assert res.procrastinate_job_id is not None
                    await session.commit()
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
                # 1. 顺序重复投递：第二次返回已存在且不重复入队，且不提交/不回滚调用方外层事务
                async with session_factory() as session1:
                    first = await defer_platform_task(
                        session1,
                        "demo.echo",
                        _EchoPayloadV1(note="首次"),
                        tenant_id=tenant_id,
                        business_op_id=seq_op_id,
                        meta=_TEST_TASK_META,
                    )
                    await session1.commit()

                async with session_factory() as session2:
                    session2.add(Plan(code="dup_outer_marker", name="外层未提交标记"))
                    await session2.flush()

                    second = await defer_platform_task(
                        session2,
                        "demo.echo",
                        _EchoPayloadV1(note="重复"),
                        tenant_id=tenant_id,
                        business_op_id=seq_op_id,
                        meta=_TEST_TASK_META,
                    )
                    assert second.status is DispatchStatus.ALREADY_EXISTS
                    assert second.already_exists is True
                    assert second.procrastinate_job_id == first.procrastinate_job_id

                    # 外部新会话不可见外层未提交标记（证明未擅自 commit）；本会话仍可见（证明未擅自 rollback）
                    async with session_factory() as probe_session:
                        external_marker = await probe_session.scalar(
                            select(Plan).where(Plan.code == "dup_outer_marker")
                        )
                        assert external_marker is None
                    internal_marker = await session2.scalar(select(Plan).where(Plan.code == "dup_outer_marker"))
                    assert internal_marker is not None

                    await session2.rollback()

                async with session_factory() as after_rollback_session:
                    assert (
                        await after_rollback_session.scalar(select(Plan).where(Plan.code == "dup_outer_marker")) is None
                    )

                assert first.status is DispatchStatus.ENQUEUED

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
                            meta=_TEST_TASK_META,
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
                async with session_factory() as session:
                    enqueued = await enqueue_tenant_task(
                        session,
                        "announcements.fanout",
                        _EchoPayloadV1(note="租户回滚"),
                        business_op_id=rollback_op_id,
                        meta=_TEST_TASK_META,
                    )
                    assert enqueued.outbox_id > 0
                    assert session.in_transaction()
                    await session.rollback()

                async with session_factory() as verify_session:
                    count = await verify_session.scalar(select(func.count()).select_from(TenantOutbox))
                    assert count == 0

                async with session_factory() as session:
                    enqueued = await enqueue_tenant_task(
                        session,
                        "announcements.fanout",
                        _EchoPayloadV1(note="租户提交"),
                        business_op_id=commit_op_id,
                        meta=_TEST_TASK_META,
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
                            meta=_TEST_TASK_META,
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
                        session,
                        echo_task,
                        _EchoPayloadV1(note="一"),
                        tenant_id=None,
                        business_op_id=uuid4(),
                        meta=_TEST_TASK_META,
                    )
                    j_v2 = await defer_platform_task(
                        session,
                        echo_task,
                        _EchoPayloadV2(note="二", repeat=2),
                        tenant_id=None,
                        business_op_id=uuid4(),
                        meta=_TEST_TASK_META,
                    )
                    j_bad_ver = await defer_platform_task(
                        session,
                        echo_task,
                        {"payload_version": 99, "note": "未知版本"},
                        tenant_id=None,
                        business_op_id=uuid4(),
                        meta=_TEST_TASK_META,
                    )
                    j_flaky = await defer_platform_task(
                        session,
                        flaky_task,
                        _EchoPayloadV1(note="恢复"),
                        tenant_id=None,
                        business_op_id=uuid4(),
                        meta=_TEST_TASK_META,
                    )
                    j_no_retry = await defer_platform_task(
                        session,
                        no_retry_task,
                        _EchoPayloadV1(note="即停"),
                        tenant_id=None,
                        business_op_id=uuid4(),
                        meta=_TEST_TASK_META,
                    )
                    await session.commit()

                with pytest.raises(UnregisteredPayloadVersionError, match="未登记的参数结构版本"):
                    echo_task.parse_payload({"payload_version": 99, "note": "未知版本"})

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

                assert any("参数结构版本未登记或非法" in rec.getMessage() for rec in caplog.records)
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
                    assert rows[j_bad_ver.procrastinate_job_id] == ("failed", 1)
                    assert rows[j_flaky.procrastinate_job_id] == ("succeeded", 3)
                    assert rows[j_no_retry.procrastinate_job_id] == ("failed", 1)
            finally:
                await engine.dispose()

        _run_async(_exercise())


async def _always_fail(_payload: TaskPayload) -> None:
    raise RuntimeError("强制失败")


def test_task_payload_with_context_field_does_not_collide_with_framework_context(
    platform_admin_url: str,
) -> None:
    """合法 TaskPayload 包含 context 字段时，与框架位置参数 context 不冲突且未登记版本仍直接失败不重试。"""
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):

        async def _exercise() -> None:
            registry = TaskRegistry()
            received_contexts: list[str] = []

            async def _handle_context_task(payload: TaskPayload) -> None:
                assert isinstance(payload, _ContextFieldPayloadV1)
                received_contexts.append(payload.context)

            ctx_task = registry.register(
                name="test.with_context_field",
                payload_models={1: _ContextFieldPayloadV1},
                retry_policy=TaskRetryPolicy(max_retries=2, wait_seconds=0),
                handler=_handle_context_task,
            )

            engine = create_platform_engine(db_url)
            session_factory = create_platform_session_factory(engine)
            try:
                async with session_factory() as session:
                    j_ok = await defer_platform_task(
                        session,
                        ctx_task,
                        _ContextFieldPayloadV1(context="业务上下文字段值"),
                        tenant_id=None,
                        business_op_id=uuid4(),
                        meta=_TEST_TASK_META,
                    )
                    j_bad_ver = await defer_platform_task(
                        session,
                        ctx_task,
                        {"payload_version": 77, "context": "未登记版本上下文"},
                        tenant_id=None,
                        business_op_id=uuid4(),
                        meta=_TEST_TASK_META,
                    )
                    await session.commit()

                proc_app = create_procrastinate_app(db_url, registry=registry)
                async with proc_app.open_async():
                    for _ in range(3):
                        await proc_app.run_worker_async(
                            queues=["default"],
                            wait=False,
                            listen_notify=False,
                            install_signal_handlers=False,
                        )

                assert received_contexts == ["业务上下文字段值"]
                async with session_factory() as verify_session:
                    rows = {
                        row["id"]: (row["status"], row["attempts"])
                        for row in (
                            await verify_session.execute(
                                text("SELECT id, status::text AS status, attempts FROM procrastinate_jobs")
                            )
                        ).mappings()
                    }
                    assert rows[j_ok.procrastinate_job_id] == ("succeeded", 1)
                    assert rows[j_bad_ver.procrastinate_job_id] == ("failed", 1)
            finally:
                await engine.dispose()

        _run_async(_exercise())


def test_worker_structured_logs_never_leak_payload_result_or_raw_invalid_version(platform_admin_url: str) -> None:
    """在独立子进程中跑通成功/重试/失败/处理器不可重试/非法版本/额外键路径，断言 stdout/stderr 零哨兵泄露。"""
    payload_sentinel = "PAYLOAD_SECRET_SENTINEL_7391"
    result_sentinel = "RESULT_SECRET_SENTINEL_8422"
    exc_sentinel = "EXC_SECRET_SENTINEL_6194"
    handler_non_retry_sentinel = "HANDLER_MARKER_3092"
    extra_key_sentinel = "EXTRA_KEY_MARKER_4185"
    bad_ver_str_sentinel = "BAD_VER_RAW_SENTINEL_9513"
    unregistered_ver_num = 884422

    script = f"""
import asyncio
import json
import os
from typing import Literal
from uuid import uuid4
from sqlalchemy import text
from app.core.config_store import ConfigStore, set_default_config_store
from app.core.logging import configure_logging
from app.core.secret_box import generate_encryption_key
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.tasks.app import create_procrastinate_app, suppress_procrastinate_logging
from app.tasks.dispatch import TaskCenterMeta, TaskPayload, defer_platform_task
from app.tasks.registry import NO_RETRY, TaskNonRetryableError, TaskRegistry, TaskRetryPolicy

class SecretPayloadV1(TaskPayload):
    payload_version: Literal[1] = 1
    secret: str

async def main() -> None:
    set_default_config_store(ConfigStore.create_defaults_store())
    configure_logging()
    suppress_procrastinate_logging()
    db_url = os.environ["TEST_LOG_DB_URL"]
    registry = TaskRegistry()
    flaky_attempts = 0

    async def handle_ok(payload: TaskPayload) -> str:
        _ = payload
        return {result_sentinel!r}

    async def handle_retry(payload: TaskPayload) -> str:
        nonlocal flaky_attempts
        _ = payload
        flaky_attempts += 1
        if flaky_attempts == 1:
            raise RuntimeError({exc_sentinel!r})
        return {result_sentinel!r}

    async def handle_fail(payload: TaskPayload) -> None:
        _ = payload
        raise RuntimeError({exc_sentinel!r})

    async def handle_non_retry(payload: TaskPayload) -> None:
        _ = payload
        raise TaskNonRetryableError({handler_non_retry_sentinel!r})

    ok_task = registry.register(
        name="logtest.ok",
        payload_models={{1: SecretPayloadV1}},
        retry_policy=TaskRetryPolicy(max_retries=2, wait_seconds=0),
        handler=handle_ok,
    )
    retry_task = registry.register(
        name="logtest.retry",
        payload_models={{1: SecretPayloadV1}},
        retry_policy=TaskRetryPolicy(max_retries=1, wait_seconds=0),
        handler=handle_retry,
    )
    fail_task = registry.register(
        name="logtest.fail",
        payload_models={{1: SecretPayloadV1}},
        retry_policy=NO_RETRY,
        handler=handle_fail,
    )
    non_retry_task = registry.register(
        name="logtest.non_retry",
        payload_models={{1: SecretPayloadV1}},
        retry_policy=TaskRetryPolicy(max_retries=3, wait_seconds=0),
        handler=handle_non_retry,
    )

    engine = create_platform_engine(db_url)
    session_factory = create_platform_session_factory(engine)
    meta = TaskCenterMeta(kind="exports.generate", title="日志哨兵测试任务")
    try:
        async with session_factory() as session:
            await defer_platform_task(
                session, ok_task, SecretPayloadV1(secret={payload_sentinel!r}),
                tenant_id=None, business_op_id=uuid4(), meta=meta,
            )
            await defer_platform_task(
                session, retry_task, SecretPayloadV1(secret={payload_sentinel!r}),
                tenant_id=None, business_op_id=uuid4(), meta=meta,
            )
            await defer_platform_task(
                session, fail_task, SecretPayloadV1(secret={payload_sentinel!r}),
                tenant_id=None, business_op_id=uuid4(), meta=meta,
            )
            j_non_retry = await defer_platform_task(
                session, non_retry_task, SecretPayloadV1(secret={payload_sentinel!r}),
                tenant_id=None, business_op_id=uuid4(), meta=meta,
            )
            j_extra_key = await defer_platform_task(
                session,
                ok_task,
                {{"payload_version": 1, "secret": {payload_sentinel!r}, {extra_key_sentinel!r}: "v"}},
                tenant_id=None,
                business_op_id=uuid4(),
                meta=meta,
            )
            await defer_platform_task(
                session, ok_task, {{"payload_version": {unregistered_ver_num}, "secret": {payload_sentinel!r}}},
                tenant_id=None, business_op_id=uuid4(), meta=meta,
            )
            await session.execute(
                text(
                    "INSERT INTO procrastinate_jobs (queue_name, task_name, args) "
                    "VALUES ('default', 'logtest.ok', CAST(:args AS jsonb))"
                ),
                {{"args": json.dumps({{"payload_version": {bad_ver_str_sentinel!r}, "secret": {payload_sentinel!r}}})}},
            )
            await session.commit()

        proc_app = create_procrastinate_app(db_url, registry=registry)
        async with proc_app.open_async():
            for _ in range(3):
                await proc_app.run_worker_async(
                    queues=["default"],
                    wait=False,
                    listen_notify=False,
                    install_signal_handlers=False,
                )

        async with session_factory() as verify_session:
            rows = {{
                row["id"]: (row["status"], row["attempts"])
                for row in (
                    await verify_session.execute(
                        text("SELECT id, status::text AS status, attempts FROM procrastinate_jobs")
                    )
                ).mappings()
            }}
            assert rows[j_non_retry.procrastinate_job_id] == ("failed", 1)
            assert rows[j_extra_key.procrastinate_job_id] == ("failed", 1)
    finally:
        await engine.dispose()

asyncio.run(main())
"""
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        proc = subprocess.run(
            [sys.executable, "-c", script],
            cwd=BACKEND_DIR,
            env={**os.environ, "TEST_LOG_DB_URL": db_url},
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"子进程执行失败：stdout={proc.stdout}\nstderr={proc.stderr}"

        combined = f"{proc.stdout}\n{proc.stderr}"
        for sentinel in (
            payload_sentinel,
            result_sentinel,
            exc_sentinel,
            handler_non_retry_sentinel,
            extra_key_sentinel,
            bad_ver_str_sentinel,
            str(unregistered_ver_num),
        ):
            assert sentinel not in combined, f"日志输出泄漏了敏感哨兵：{sentinel}"

        json_records = [json.loads(line) for line in proc.stderr.splitlines() if line.strip().startswith("{")]
        task_records = [rec for rec in json_records if rec.get("logger") == "app.tasks.app"]
        statuses = {rec.get("status") for rec in task_records}
        assert {"doing", "succeeded", "retrying", "failed"} <= statuses
        assert all(
            rec.get("job_id") is not None
            and rec.get("task_name")
            and rec.get("queue") == "default"
            and isinstance(rec.get("attempts"), int)
            for rec in task_records
        )
        assert any(
            rec.get("exception_type") == "UnregisteredPayloadVersionError"
            and "参数结构版本未登记或非法" in str(rec.get("message", ""))
            for rec in task_records
        )
        assert any(
            rec.get("exception_type") == "InvalidTaskPayloadError" and "参数校验失败" in str(rec.get("message", ""))
            for rec in task_records
        )
        assert any(
            rec.get("exception_type") == "TaskNonRetryableError" and "不可重试错误" in str(rec.get("message", ""))
            for rec in task_records
        )


def test_healthcheck_reports_unhealthy_without_heartbeat_and_healthy_when_worker_runs(
    platform_admin_url: str,
) -> None:
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        env = {
            **os.environ,
            "PLATFORM_DATABASE_URL": db_url,
            "TOKEN_SIGNING_KEY": secrets.token_hex(32),
            "CONFIG_ENCRYPTION_KEY": generate_encryption_key(),
            "APP_ENV": "test",
        }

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


def test_healthcheck_reports_missing_schema_missing_functions_and_unreachable_db(platform_admin_url: str) -> None:
    # 1. 可连但缺少 Procrastinate 表
    with temporary_tenant_database(platform_admin_url) as (_db_name, no_queue_db_url):
        missing = _run_async(check_worker_health(no_queue_db_url))
        assert missing.ok is False
        assert "缺少 Procrastinate" in missing.message

    # 2. 保留 4 张表与有效心跳，删掉正确签名函数但建一个同名零参重载 -> CLI 退出码仍非 0
    with temporary_platform_database(platform_admin_url) as (_db_name, broken_fn_db_url):
        sync_engine = create_engine(broken_fn_db_url, poolclass=NullPool)
        try:
            with sync_engine.begin() as conn:
                conn.execute(text("INSERT INTO procrastinate_workers DEFAULT VALUES"))
                conn.execute(text("DROP FUNCTION procrastinate_fetch_job_v2(character varying[], bigint)"))
                conn.execute(
                    text("CREATE FUNCTION procrastinate_fetch_job_v2() RETURNS void LANGUAGE sql AS $$ SELECT NULL; $$")
                )
        finally:
            sync_engine.dispose()

        env = {
            **os.environ,
            "PLATFORM_DATABASE_URL": broken_fn_db_url,
            "TOKEN_SIGNING_KEY": secrets.token_hex(32),
            "CONFIG_ENCRYPTION_KEY": generate_encryption_key(),
            "APP_ENV": "test",
        }
        cli_missing_fn = subprocess.run(
            [sys.executable, "-m", "app.tasks.worker", "healthcheck"],
            cwd=BACKEND_DIR,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert cli_missing_fn.returncode != 0
        assert "缺少 Procrastinate 核心函数" in cli_missing_fn.stderr
        assert "procrastinate_fetch_job_v2(character varying[], bigint)" in cli_missing_fn.stderr

    # 3. 不可达端口：返回中文失败原因且绝不泄露口令
    secret_pw = "super_secret_probe_pw"
    bad_url = f"postgresql+psycopg://postgres:{secret_pw}@127.0.0.1:1/postgres"
    unreachable = _run_async(check_worker_health(bad_url))
    assert unreachable.ok is False
    assert "无法连接" in unreachable.message
    assert secret_pw not in unreachable.message


def test_periodic_analysis_schedule_dispatch_executes_via_procrastinate_deferrer_and_rejects_extra_fields(
    platform_admin_url: str,
) -> None:
    """真实 Procrastinate PeriodicDeferrer 注入 timestamp 后由 worker 消费成功，同时对额外字段保持严格拒绝。"""
    from procrastinate.periodic import PeriodicDeferrer

    from app.tasks.analysis_schedules import ANALYSIS_SCHEDULE_DISPATCH_TASK_NAME
    from app.tasks.app import TASK_MODULE_PATHS, import_task_modules
    from app.tasks.worker import drain_queued_tasks_once

    import_task_modules(TASK_MODULE_PATHS)

    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):

        async def _exercise() -> tuple[dict[str, object], tuple[str, int], tuple[str, int]]:
            proc_app = create_procrastinate_app(db_url)
            periodic_task = proc_app.periodic_registry.periodic_tasks[(ANALYSIS_SCHEDULE_DISPATCH_TASK_NAME, "")]
            deferrer = PeriodicDeferrer(proc_app.periodic_registry)
            scheduled_ts = 1797578280
            async with proc_app.open_async():
                await deferrer.defer_jobs([(periodic_task, scheduled_ts)])

            engine = create_platform_engine(db_url)
            try:
                async with engine.begin() as conn:
                    periodic_row = (
                        (
                            await conn.execute(
                                text(
                                    "SELECT id, args FROM procrastinate_jobs "
                                    "WHERE task_name = :task_name ORDER BY id DESC LIMIT 1"
                                ),
                                {"task_name": ANALYSIS_SCHEDULE_DISPATCH_TASK_NAME},
                            )
                        )
                        .mappings()
                        .one()
                    )
                    periodic_job_id = int(periodic_row["id"])
                    periodic_args = dict(periodic_row["args"])

                    # 再插入一条携带未声明额外字段的恶意载荷作业，确认不放宽校验
                    bad_job_id = int(
                        (
                            await conn.execute(
                                text(
                                    "INSERT INTO procrastinate_jobs (queue_name, task_name, args) "
                                    "VALUES ('default', :task_name, CAST(:args AS jsonb)) RETURNING id"
                                ),
                                {
                                    "task_name": ANALYSIS_SCHEDULE_DISPATCH_TASK_NAME,
                                    "args": json.dumps(
                                        {
                                            "payload_version": 1,
                                            "timestamp": scheduled_ts,
                                            "undeclared_extra": "must_reject",
                                        }
                                    ),
                                },
                            )
                        ).scalar_one()
                    )
            finally:
                await engine.dispose()

            await drain_queued_tasks_once(db_url, concurrency=1)

            verify_engine = create_platform_engine(db_url)
            try:
                async with verify_engine.connect() as conn:
                    rows = {
                        int(row["id"]): (str(row["status"]), int(row["attempts"]))
                        for row in (
                            await conn.execute(
                                text("SELECT id, status::text AS status, attempts FROM procrastinate_jobs")
                            )
                        ).mappings()
                    }
            finally:
                await verify_engine.dispose()

            return periodic_args, rows[periodic_job_id], rows[bad_job_id]

        periodic_args, periodic_outcome, bad_outcome = _run_async(_exercise())
        assert periodic_args == {"payload_version": 1, "timestamp": 1797578280}
        assert periodic_outcome == ("succeeded", 1)
        assert bad_outcome == ("failed", 1)
