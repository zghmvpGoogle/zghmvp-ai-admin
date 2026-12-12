"""发件箱转交循环、租户任务执行辅助与 worker 启动合流真实 PostgreSQL 18 集成测试。"""

import asyncio
import json
import logging
import os
import secrets
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Coroutine, Generator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from procrastinate.jobs import Status
from pydantic import SecretStr
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.pool import NullPool

from app.core.errors import ErrorCode
from app.core.logging import JsonLogFormatter
from app.core.secret_box import generate_encryption_key
from app.core.settings import AppEnv, Settings
from app.db.platform.accounts import PlatformAccount
from app.db.platform.plans import Plan
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.platform.task_dispatches import TaskDispatch
from app.db.platform.tenants import Tenant, TenantLifecycleStatus, TenantMigrationStatus
from app.db.tenant.meta import TenantMeta
from app.db.tenant.outbox import TenantOutbox
from app.tasks import worker as worker_module
from app.tasks.app import create_procrastinate_app
from app.tasks.dispatch import (
    DispatchStatus,
    TaskCenterMeta,
    TenantTaskPayload,
    defer_platform_task,
    enqueue_tenant_task,
)
from app.tasks.outbox_relay import (
    mark_outbox_row_relayed,
    relay_all_ready_tenants_once,
    relay_tenant_outbox,
)
from app.tasks.registry import NO_RETRY, TaskPayload, TaskRegistry, TaskRetryPolicy
from app.tasks.tenant_context import (
    TaskRuntimeContext,
    TenantTaskFailureReason,
    TenantTaskMaintenanceError,
    TenantTaskUnavailableError,
    bind_task_runtime,
    open_tenant_task_session,
    run_tenant_task_context,
)
from app.tasks.worker import WorkerSubsystemError, run_worker_async
from app.tenancy import (
    TenantEnginePool,
    TenantUnavailableReason,
    get_platform_schema_head,
    get_tenant_schema_head,
    open_tenant_session,
    tenant_database_name,
    tenant_identity_marker,
)
from tests.conftest import ALEMBIC_INI, BACKEND_DIR, TEST_STORAGE_ROOT, temporary_platform_database
from tests.support.pg import set_database_comment as _set_database_comment
from tests.support.pg import temporary_tenant_database

_PREVIOUS_PLATFORM_REVISION = "b576e8202ba1"


_TEST_TASK_META = TaskCenterMeta(
    kind="exports.generate",
    title="测试队列任务",
)


class _TenantNotePayloadV1(TenantTaskPayload):
    payload_version: Literal[1] = 1
    note: str


class _PlainPlatformPayloadV1(TaskPayload):
    payload_version: Literal[1] = 1
    note: str


def _run_async[T](coro: Coroutine[object, object, T]) -> T:
    return asyncio.run(coro)


def _random_tenant_code(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex[:8]}"


@contextmanager
def _managed_tenant_database(
    raw_admin_url: str,
    *,
    tenant_code: str,
    comment: str | None = None,
) -> Generator[str]:
    """创建带身份标记并迁移至 head 的临时租户库，退出时强制删除，保证零残留。"""
    with temporary_tenant_database(
        raw_admin_url,
        db_name=tenant_database_name(tenant_code),
        comment=comment,
        migrate=True,
    ) as db_name:
        yield db_name


def _assert_databases_removed(raw_admin_url: str, db_names: tuple[str, ...]) -> None:
    admin_engine = create_engine(make_url(raw_admin_url), poolclass=NullPool)
    try:
        with admin_engine.connect() as conn:
            remaining = conn.execute(
                text("SELECT datname FROM pg_database WHERE datname = ANY(:names)"),
                {"names": list(db_names)},
            ).all()
            assert remaining == [], f"检测到残留临时库：{remaining}"
    finally:
        admin_engine.dispose()


async def _seed_tenant_row(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    code: str,
    lifecycle_status: TenantLifecycleStatus = TenantLifecycleStatus.READY,
    schema_revision: str | None = None,
    expires_at: datetime | None = None,
) -> Tenant:
    suffix = uuid4().hex[:8]
    initiator = PlatformAccount(
        username=f"relay_init_{suffix}",
        display_name=f"发起人_{suffix}",
        email=f"relay_init_{suffix}@example.com",
        password_hash="$argon2id$v=19$m=65536,t=3,p=4$dummy$hash",
    )
    plan = Plan(code=f"relay_plan_{suffix}", name=f"转交测试套餐_{suffix}")
    session.add_all([initiator, plan])
    await session.flush()

    tenant = Tenant(
        id=tenant_id,
        code=code,
        name=f"转交测试租户_{code}",
        plan_id=plan.id,
        lifecycle_status=lifecycle_status,
        expires_at=expires_at,
        database_name=tenant_database_name(code),
        schema_revision=schema_revision,
        migration_status=TenantMigrationStatus.COMPLETED
        if schema_revision is not None
        else TenantMigrationStatus.PENDING,
        initiated_by_account_id=initiator.id,
    )
    session.add(tenant)
    await session.commit()
    await session.refresh(tenant)
    return tenant


def test_tenant_plan_limits_parallel_claims_across_workers(platform_admin_url: str) -> None:
    """两个 worker 同时领取时，甲租户导出占满配额，甲的计算继续排队且乙可先执行。"""
    with temporary_platform_database(platform_admin_url) as (_, url):

        async def _exercise() -> None:
            engine = create_platform_engine(url)
            factory = create_platform_session_factory(engine)
            a, b = uuid4(), uuid4()
            try:
                async with factory() as ps:
                    for tenant_id in (a, b):
                        tenant = await _seed_tenant_row(ps, tenant_id=tenant_id, code=_random_tenant_code("limit"))
                        plan = await ps.get(Plan, tenant.plan_id)
                        assert plan is not None
                        plan.max_concurrent_tasks = 1
                        await ps.commit()
                    ids = []
                    for tenant_id, task_name in (
                        (a, "exports.generate"),
                        (a, "assessments.run_monthly_calculation"),
                        (b, "exports.generate"),
                        (a, "exports.generate"),
                    ):
                        payload = {"payload_version": 1, "tenant_id": str(tenant_id)}
                        if task_name == "exports.generate":
                            payload["export_id"] = str(uuid4())
                        else:
                            payload.update(
                                batch_id=str(uuid4()),
                                scheme_id=str(uuid4()),
                                assessment_month="2026-12",
                                initiator_account_id=str(uuid4()),
                                initiator_employee_id=str(uuid4()),
                            )
                        deferred = await defer_platform_task(
                            ps, task_name, payload, tenant_id=tenant_id, business_op_id=uuid4(), meta=_TEST_TASK_META
                        )
                        ids.append(deferred.procrastinate_job_id)
                    await ps.commit()
                first, second = create_procrastinate_app(url), create_procrastinate_app(url)
                async with first.open_async(), second.open_async():
                    m1, m2 = first.job_manager, second.job_manager
                    w1, w2 = await m1.register_worker(), await m2.register_worker()
                    jobs = await asyncio.gather(m1.fetch_job(["default"], w1), m2.fetch_job(["default"], w2))
                    assert {job.id for job in jobs if job} == {ids[0], ids[2]}
                    assert await m1.fetch_job(["default"], w1) is None
                    await m1.finish_job(next(job for job in jobs if job and job.id == ids[0]), Status.SUCCEEDED, False)
                    next_job = await m2.fetch_job(["default"], w2)
                    assert next_job is not None
                    assert next_job.id == ids[1]
                    assert next_job.attempts == 0
                    assert await m1.fetch_job(["default"], w1) is None
                    async with factory() as ps, ps.begin():
                        await ps.execute(
                            text(
                                "UPDATE plans SET max_concurrent_tasks=2 "
                                "WHERE id=(SELECT plan_id FROM tenants WHERE id=:a)"
                            ),
                            {"a": a},
                        )
                    last = await m1.fetch_job(["default"], w1)
                    assert last is not None
                    assert last.id == ids[3]
                    assert last.attempts == 0
            finally:
                await engine.dispose()

        asyncio.run(_exercise())


def test_crash_after_platform_commit_before_tenant_mark_deduplicates_and_executes_once(
    platform_admin_url: str,
) -> None:
    """【硬验收】平台库已提交、租户库未标记处中断后重试：严格只入队一次、补写标记，并由真实 worker 执行成功。"""
    tenant_head = get_tenant_schema_head()
    code_a = _random_tenant_code("crash_a")
    code_b = _random_tenant_code("crash_b")
    id_a = uuid4()
    id_b = uuid4()

    with (
        temporary_platform_database(platform_admin_url) as (plat_db, plat_url),
        _managed_tenant_database(platform_admin_url, tenant_code=code_a, comment=tenant_identity_marker(id_a)) as db_a,
        _managed_tenant_database(platform_admin_url, tenant_code=code_b, comment=tenant_identity_marker(id_b)) as db_b,
    ):

        async def _scenario() -> None:
            platform_engine = create_platform_engine(plat_url)
            platform_factory = create_platform_session_factory(platform_engine)
            pool = TenantEnginePool()
            registry = TaskRegistry()
            executed_notes: list[tuple[UUID, str]] = []

            async def _handle_note(payload: TaskPayload) -> str:
                assert isinstance(payload, _TenantNotePayloadV1)

                async def _write_meta(t_session: AsyncSession) -> str:
                    existing = await t_session.get(TenantMeta, 1)
                    if existing is None:
                        t_session.add(TenantMeta(id=1, tenant_id=payload.tenant_id, tenant_code=code_a))
                    executed_notes.append((payload.tenant_id, payload.note))
                    return "ok"

                return await run_tenant_task_context(payload.tenant_id, _write_meta)

            note_task = registry.register(
                name="s2t6.crash_note",
                payload_models={1: _TenantNotePayloadV1},
                retry_policy=TaskRetryPolicy(max_retries=2, wait_seconds=0),
                handler=_handle_note,
            )

            try:
                async with platform_factory() as p_sess:
                    await _seed_tenant_row(p_sess, tenant_id=id_a, code=code_a, schema_revision=tenant_head)
                    await _seed_tenant_row(p_sess, tenant_id=id_b, code=code_b, schema_revision=tenant_head)

                op_first = uuid4()
                op_crash = uuid4()

                # 在租户 A 写入 2 条待转交任务：第一条正常标记，第二条在标记前模拟崩溃
                async with (
                    platform_factory() as p_sess,
                    open_tenant_session(id_a, platform_session=p_sess, engine_pool=pool) as t_sess,
                ):
                    await enqueue_tenant_task(
                        t_sess,
                        note_task,
                        _TenantNotePayloadV1(tenant_id=id_a, note="首条保留已标记"),
                        business_op_id=op_first,
                        meta=_TEST_TASK_META,
                    )
                    await enqueue_tenant_task(
                        t_sess,
                        note_task,
                        _TenantNotePayloadV1(tenant_id=id_a, note="崩溃后补标记并执行"),
                        business_op_id=op_crash,
                        meta=_TEST_TASK_META,
                    )
                    await t_sess.commit()

                # 故障注入：仅对 op_crash 在“平台库已提交、租户库未标记”处抛错
                async def _faulty_mark_relayed(
                    tenant_session: AsyncSession,
                    row: TenantOutbox,
                    relayed_at: datetime,
                ) -> None:
                    if row.business_op_id == op_crash:
                        raise RuntimeError("模拟平台提交后租户标记前进程中断")
                    await mark_outbox_row_relayed(tenant_session, row, relayed_at)

                with pytest.raises(RuntimeError, match="模拟平台提交后租户标记前进程中断"):
                    await relay_tenant_outbox(
                        id_a,
                        platform_factory,
                        registry=registry,
                        engine_pool=pool,
                        mark_relayed=_faulty_mark_relayed,
                    )

                # 断言崩溃现场：平台库两条都已入队（各 1 条），租户库首条已保留标记、崩溃条仍 relayed_at IS NULL
                async with platform_factory() as p_sess:
                    dispatches = (await p_sess.scalars(select(TaskDispatch).order_by(TaskDispatch.id.asc()))).all()
                    assert [d.business_op_id for d in dispatches] == [op_first, op_crash]
                    assert all(d.tenant_id == id_a and d.procrastinate_job_id is not None for d in dispatches)
                    jobs_count = await p_sess.scalar(text("SELECT COUNT(*) FROM procrastinate_jobs"))
                    assert jobs_count == 2

                async with (
                    platform_factory() as p_sess,
                    open_tenant_session(id_a, platform_session=p_sess, engine_pool=pool) as t_sess,
                ):
                    rows = (await t_sess.scalars(select(TenantOutbox).order_by(TenantOutbox.id.asc()))).all()
                    assert len(rows) == 2
                    assert rows[0].business_op_id == op_first
                    assert rows[0].relayed_at is not None
                    assert rows[0].attempt_count == 1
                    assert rows[1].business_op_id == op_crash
                    assert rows[1].relayed_at is None
                    assert rows[1].attempt_count == 0

                # 移除故障，再次运行全量转交循环：op_crash 命中去重唯一键，不重复入队，且补写 relayed_at
                summary = await relay_all_ready_tenants_once(
                    platform_factory,
                    registry=registry,
                    engine_pool=pool,
                )
                assert summary.scanned_tenants == 2
                assert summary.relayed_count == 0
                assert summary.deduplicated_count == 1
                assert summary.rejected_count == 0
                assert summary.failed_tenants == 0

                async with platform_factory() as p_sess:
                    assert await p_sess.scalar(select(func.count()).select_from(TaskDispatch)) == 2
                    assert await p_sess.scalar(text("SELECT COUNT(*) FROM procrastinate_jobs")) == 2

                async with (
                    platform_factory() as p_sess,
                    open_tenant_session(id_a, platform_session=p_sess, engine_pool=pool) as t_sess,
                ):
                    crashed_row = await t_sess.scalar(
                        select(TenantOutbox).where(TenantOutbox.business_op_id == op_crash)
                    )
                    assert crashed_row is not None
                    assert crashed_row.relayed_at is not None
                    assert crashed_row.attempt_count == 1
                    assert crashed_row.last_error is None

                # 使用真实 Procrastinate worker 实际消费执行，证明投递的任务真实可执行成功
                proc_app = create_procrastinate_app(plat_url, registry=registry)
                runtime_ctx = TaskRuntimeContext(platform_session_factory=platform_factory, engine_pool=pool)
                with bind_task_runtime(runtime_ctx):
                    async with proc_app.open_async():
                        await proc_app.run_worker_async(
                            queues=["default"],
                            wait=False,
                            listen_notify=False,
                            install_signal_handlers=False,
                        )

                assert sorted(executed_notes) == sorted([(id_a, "首条保留已标记"), (id_a, "崩溃后补标记并执行")])
                async with platform_factory() as p_sess:
                    statuses = (
                        await p_sess.scalars(text("SELECT status::text FROM procrastinate_jobs ORDER BY id ASC"))
                    ).all()
                    assert statuses == ["succeeded", "succeeded"]

                async with (
                    platform_factory() as p_sess,
                    open_tenant_session(id_a, platform_session=p_sess, engine_pool=pool) as t_sess,
                ):
                    meta = await t_sess.get(TenantMeta, 1)
                    assert meta is not None
                    assert meta.tenant_id == id_a
                    assert meta.tenant_code == code_a
            finally:
                await pool.dispose_all()
                await platform_engine.dispose()

        _run_async(_scenario())

    _assert_databases_removed(platform_admin_url, (plat_db, db_a, db_b))


def test_concurrent_relay_coroutines_deduplicate_every_business_op(platform_admin_url: str) -> None:
    """【硬验收】两个转交协程并发跑同一租户，每个 business_op_id 严格只入队一次且全部标记已转交。"""
    tenant_head = get_tenant_schema_head()
    code_a = _random_tenant_code("conc_a")
    code_b = _random_tenant_code("conc_b")
    id_a = uuid4()
    id_b = uuid4()

    with (
        temporary_platform_database(platform_admin_url) as (plat_db, plat_url),
        _managed_tenant_database(platform_admin_url, tenant_code=code_a, comment=tenant_identity_marker(id_a)) as db_a,
        _managed_tenant_database(platform_admin_url, tenant_code=code_b, comment=tenant_identity_marker(id_b)) as db_b,
    ):

        async def _scenario() -> None:
            platform_engine = create_platform_engine(plat_url)
            platform_factory = create_platform_session_factory(platform_engine)
            pool_1 = TenantEnginePool()
            pool_2 = TenantEnginePool()
            registry = TaskRegistry()

            async def _noop(payload: TaskPayload) -> None:
                _ = payload

            task = registry.register(
                name="s2t6.concurrent",
                payload_models={1: _TenantNotePayloadV1},
                retry_policy=NO_RETRY,
                handler=_noop,
            )

            try:
                async with platform_factory() as p_sess:
                    await _seed_tenant_row(p_sess, tenant_id=id_a, code=code_a, schema_revision=tenant_head)
                    await _seed_tenant_row(p_sess, tenant_id=id_b, code=code_b, schema_revision=tenant_head)

                op_ids = [uuid4() for _ in range(16)]
                async with (
                    platform_factory() as p_sess,
                    open_tenant_session(id_a, platform_session=p_sess, engine_pool=pool_1) as t_sess,
                ):
                    for idx, op_id in enumerate(op_ids):
                        await enqueue_tenant_task(
                            t_sess,
                            task,
                            _TenantNotePayloadV1(tenant_id=id_a, note=f"并发任务-{idx}"),
                            business_op_id=op_id,
                            meta=_TEST_TASK_META,
                        )
                    await t_sess.commit()

                    # 同一 business_op_id 重复写入租户发件箱被唯一键拒绝
                    with pytest.raises(IntegrityError):
                        await enqueue_tenant_task(
                            t_sess,
                            task,
                            _TenantNotePayloadV1(tenant_id=id_a, note="重复业务操作"),
                            business_op_id=op_ids[0],
                            meta=_TEST_TASK_META,
                        )
                    await t_sess.rollback()

                res1, res2 = await asyncio.gather(
                    relay_tenant_outbox(
                        id_a,
                        platform_factory,
                        registry=registry,
                        engine_pool=pool_1,
                        batch_size=5,
                    ),
                    relay_tenant_outbox(
                        id_a,
                        platform_factory,
                        registry=registry,
                        engine_pool=pool_2,
                        batch_size=5,
                    ),
                )

                assert res1.rejected_count == 0
                assert res2.rejected_count == 0
                assert (res1.relayed_count + res2.relayed_count) == len(op_ids)
                assert (res1.deduplicated_count + res2.deduplicated_count) == 0

                async with platform_factory() as p_sess:
                    dispatches = (await p_sess.scalars(select(TaskDispatch))).all()
                    assert len(dispatches) == len(op_ids)
                    assert {d.business_op_id for d in dispatches} == set(op_ids)
                    assert await p_sess.scalar(text("SELECT COUNT(*) FROM procrastinate_jobs")) == len(op_ids)

                async with (
                    platform_factory() as p_sess,
                    open_tenant_session(id_a, platform_session=p_sess, engine_pool=pool_1) as t_sess,
                ):
                    pending = await t_sess.scalar(
                        select(func.count()).select_from(TenantOutbox).where(TenantOutbox.relayed_at.is_(None))
                    )
                    assert pending == 0
            finally:
                await pool_1.dispose_all()
                await pool_2.dispose_all()
                await platform_engine.dispose()

        _run_async(_scenario())

    _assert_databases_removed(platform_admin_url, (plat_db, db_a, db_b))


def test_poison_rows_exceeding_batch_size_do_not_starve_valid_rows_in_single_round(
    platform_admin_url: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """【硬验收 / PR #42 衔接】单轮内毒行数 >= batch_size 时，键集翻页绝不饿死后续正常行，且不泄露敏感值。"""
    tenant_head = get_tenant_schema_head()
    code_a = _random_tenant_code("poison_a")
    code_b = _random_tenant_code("poison_b")
    id_a = uuid4()
    id_b = uuid4()
    formatter = JsonLogFormatter()

    secret_sentinels = (
        "POISON_SECRET_ALPHA_9182",
        "POISON_SECRET_BETA_7341",
        "POISON_SECRET_GAMMA_5520",
        "POISON_SECRET_DELTA_6409",
        "EXTRA_UNDECLARED_KEY_8831",
        "BAD_RAW_VERSION_STR_4490",
        "998877",
    )

    with (
        temporary_platform_database(platform_admin_url) as (plat_db, plat_url),
        _managed_tenant_database(platform_admin_url, tenant_code=code_a, comment=tenant_identity_marker(id_a)) as db_a,
        _managed_tenant_database(platform_admin_url, tenant_code=code_b, comment=tenant_identity_marker(id_b)) as db_b,
    ):

        async def _scenario() -> None:
            platform_engine = create_platform_engine(plat_url)
            platform_factory = create_platform_session_factory(platform_engine)
            pool = TenantEnginePool()
            registry = TaskRegistry()

            async def _noop(payload: TaskPayload) -> None:
                _ = payload

            valid_task = registry.register(
                name="s2t6.valid_after_poison",
                payload_models={1: _TenantNotePayloadV1},
                retry_policy=NO_RETRY,
                handler=_noop,
            )

            try:
                async with platform_factory() as p_sess:
                    await _seed_tenant_row(p_sess, tenant_id=id_a, code=code_a, schema_revision=tenant_head)
                    await _seed_tenant_row(p_sess, tenant_id=id_b, code=code_b, schema_revision=tenant_head)

                poison_ops = [uuid4() for _ in range(4)]
                valid_op = uuid4()

                # 先插 4 条毒行（batch_size=3 -> 毒行数 >= batch_size），再插 1 条正常行
                async with (
                    platform_factory() as p_sess,
                    open_tenant_session(id_a, platform_session=p_sess, engine_pool=pool) as t_sess,
                ):
                    t_sess.add_all(
                        [
                            TenantOutbox(
                                business_op_id=poison_ops[0],
                                task_name="s2t6.unregistered_task_a",
                                payload={"payload_version": 1, "secret": "POISON_SECRET_ALPHA_9182"},
                            ),
                            TenantOutbox(
                                business_op_id=poison_ops[1],
                                task_name=valid_task.name,
                                payload={
                                    "payload_version": 998877,
                                    "tenant_id": str(id_a),
                                    "note": "POISON_SECRET_BETA_7341",
                                },
                            ),
                            TenantOutbox(
                                business_op_id=poison_ops[2],
                                task_name=valid_task.name,
                                payload={
                                    "payload_version": 1,
                                    "tenant_id": str(id_a),
                                    "note": "POISON_SECRET_GAMMA_5520",
                                    "EXTRA_UNDECLARED_KEY_8831": "val",
                                },
                            ),
                            TenantOutbox(
                                business_op_id=poison_ops[3],
                                task_name=valid_task.name,
                                payload={
                                    "payload_version": "BAD_RAW_VERSION_STR_4490",
                                    "tenant_id": str(id_a),
                                    "note": "POISON_SECRET_DELTA_6409",
                                },
                            ),
                        ]
                    )
                    await t_sess.flush()
                    await enqueue_tenant_task(
                        t_sess,
                        valid_task,
                        _TenantNotePayloadV1(tenant_id=id_a, note="毒行之后必须被同一轮转交"),
                        business_op_id=valid_op,
                        meta=_TEST_TASK_META,
                    )
                    await t_sess.commit()

                # 仅执行一轮转交（batch_size=3）
                with caplog.at_level(logging.WARNING, logger="app.tasks.outbox_relay"):
                    summary = await relay_all_ready_tenants_once(
                        platform_factory,
                        registry=registry,
                        engine_pool=pool,
                        batch_size=3,
                    )

                assert summary.scanned_tenants == 2
                assert summary.rejected_count == 4
                assert summary.relayed_count == 1
                assert summary.failed_tenants == 0

                # 验证 4 条毒行均记录了安全中文错误、attempt_count >= 1、relayed_at IS NULL，正常行已转交
                async with (
                    platform_factory() as p_sess,
                    open_tenant_session(id_a, platform_session=p_sess, engine_pool=pool) as t_sess,
                ):
                    all_rows = (await t_sess.scalars(select(TenantOutbox).order_by(TenantOutbox.id.asc()))).all()
                    assert len(all_rows) == 5
                    for poison_row in all_rows[:4]:
                        assert poison_row.relayed_at is None
                        assert poison_row.attempt_count == 1
                        assert poison_row.last_error is not None
                        assert any(kw in poison_row.last_error for kw in ("未登记", "非法", "校验失败"))
                        for sentinel in secret_sentinels:
                            assert sentinel not in poison_row.last_error

                    ok_row = all_rows[4]
                    assert ok_row.business_op_id == valid_op
                    assert ok_row.relayed_at is not None
                    assert ok_row.attempt_count == 1
                    assert ok_row.last_error is None

                async with platform_factory() as p_sess:
                    dispatches = (await p_sess.scalars(select(TaskDispatch))).all()
                    assert len(dispatches) == 1
                    assert dispatches[0].business_op_id == valid_op
                    assert await p_sess.scalar(text("SELECT COUNT(*) FROM procrastinate_jobs")) == 1

                # 结构化 JSON 日志带 tenant_id、business_op_id、task_name、exception_type，且零哨兵泄露
                formatted_logs = [json.loads(formatter.format(rec)) for rec in caplog.records]
                rejected_logs = [item for item in formatted_logs if item.get("status") == "rejected"]
                assert len(rejected_logs) == 4
                assert {item.get("business_op_id") for item in rejected_logs} == {str(op) for op in poison_ops}
                assert all(
                    item.get("tenant_id") == str(id_a) and item.get("task_name") and item.get("exception_type")
                    for item in rejected_logs
                )
                serialized_logs = json.dumps(formatted_logs, ensure_ascii=False)
                for sentinel in secret_sentinels:
                    assert sentinel not in serialized_logs
            finally:
                await pool.dispose_all()
                await platform_engine.dispose()

        _run_async(_scenario())

    _assert_databases_removed(platform_admin_url, (plat_db, db_a, db_b))


def test_maintenance_disabled_pause_resume_and_single_tenant_fault_isolation(
    platform_admin_url: str,
) -> None:
    """维护中 / 停用 / 到期 / 库版本落后租户暂停转交，恢复 ready 后继续；单租户连接故障不中断同轮其他租户。"""
    tenant_head = get_tenant_schema_head()
    code_a = _random_tenant_code("state_a")
    code_b = _random_tenant_code("state_b")
    id_a = uuid4()
    id_b = uuid4()

    with (
        temporary_platform_database(platform_admin_url) as (plat_db, plat_url),
        _managed_tenant_database(platform_admin_url, tenant_code=code_a, comment=tenant_identity_marker(id_a)) as db_a,
        _managed_tenant_database(platform_admin_url, tenant_code=code_b, comment=tenant_identity_marker(id_b)) as db_b,
    ):

        async def _scenario() -> None:
            platform_engine = create_platform_engine(plat_url)
            platform_factory = create_platform_session_factory(platform_engine)
            pool = TenantEnginePool()
            registry = TaskRegistry()

            async def _noop(payload: TaskPayload) -> None:
                _ = payload

            task = registry.register(
                name="s2t6.lifecycle",
                payload_models={1: _TenantNotePayloadV1},
                retry_policy=NO_RETRY,
                handler=_noop,
            )

            try:
                # 1. 先以 ready 建库并各写 1 条发件箱行，再分别切为 maintenance 与 disabled
                async with platform_factory() as p_sess:
                    await _seed_tenant_row(p_sess, tenant_id=id_a, code=code_a, schema_revision=tenant_head)
                    await _seed_tenant_row(p_sess, tenant_id=id_b, code=code_b, schema_revision=tenant_head)

                op_a = uuid4()
                op_b = uuid4()
                async with platform_factory() as p_sess:
                    async with open_tenant_session(id_a, platform_session=p_sess, engine_pool=pool) as sess_a:
                        await enqueue_tenant_task(
                            sess_a,
                            task,
                            _TenantNotePayloadV1(tenant_id=id_a, note="租户A"),
                            business_op_id=op_a,
                            meta=_TEST_TASK_META,
                        )
                        await sess_a.commit()
                    async with open_tenant_session(id_b, platform_session=p_sess, engine_pool=pool) as sess_b:
                        await enqueue_tenant_task(
                            sess_b,
                            task,
                            _TenantNotePayloadV1(tenant_id=id_b, note="租户B"),
                            business_op_id=op_b,
                            meta=_TEST_TASK_META,
                        )
                        await sess_b.commit()

                async with platform_factory() as p_sess:
                    row_a = await p_sess.get(Tenant, id_a)
                    row_b = await p_sess.get(Tenant, id_b)
                    assert row_a is not None
                    assert row_b is not None
                    row_a.lifecycle_status = TenantLifecycleStatus.MAINTENANCE
                    row_b.lifecycle_status = TenantLifecycleStatus.DISABLED
                    await p_sess.commit()

                # 维护中与停用租户均不转交
                paused_summary = await relay_all_ready_tenants_once(
                    platform_factory, registry=registry, engine_pool=pool
                )
                assert paused_summary.scanned_tenants == 0
                assert paused_summary.relayed_count == 0

                direct_maint = await relay_tenant_outbox(id_a, platform_factory, registry=registry, engine_pool=pool)
                assert direct_maint.paused is True
                assert direct_maint.pause_code is ErrorCode.TENANT_MAINTENANCE

                direct_disabled = await relay_tenant_outbox(id_b, platform_factory, registry=registry, engine_pool=pool)
                assert direct_disabled.paused is True
                assert direct_disabled.pause_code is ErrorCode.TENANT_UNAVAILABLE

                # 库版本落后或已到期同样暂停
                async with platform_factory() as p_sess:
                    row_a = await p_sess.get(Tenant, id_a)
                    assert row_a is not None
                    row_a.lifecycle_status = TenantLifecycleStatus.READY
                    row_a.schema_revision = "outdated_rev"
                    await p_sess.commit()

                lagging_summary = await relay_all_ready_tenants_once(
                    platform_factory, registry=registry, engine_pool=pool
                )
                assert lagging_summary.scanned_tenants == 0
                assert lagging_summary.relayed_count == 0

                async with platform_factory() as p_sess:
                    row_a = await p_sess.get(Tenant, id_a)
                    assert row_a is not None
                    row_a.schema_revision = tenant_head
                    row_a.expires_at = datetime.now(UTC) - timedelta(minutes=1)
                    await p_sess.commit()

                expired_summary = await relay_all_ready_tenants_once(
                    platform_factory, registry=registry, engine_pool=pool
                )
                assert expired_summary.scanned_tenants == 0
                assert expired_summary.relayed_count == 0

                # 2. 恢复租户 A 为 ready（无过期），租户 B 保持 disabled -> 仅租户 A 成功转交
                async with platform_factory() as p_sess:
                    row_a = await p_sess.get(Tenant, id_a)
                    assert row_a is not None
                    row_a.expires_at = None
                    await p_sess.commit()

                resumed_summary = await relay_all_ready_tenants_once(
                    platform_factory, registry=registry, engine_pool=pool
                )
                assert resumed_summary.scanned_tenants == 1
                assert resumed_summary.relayed_count == 1
                assert resumed_summary.failed_tenants == 0

                async with platform_factory() as p_sess:
                    dispatches = (await p_sess.scalars(select(TaskDispatch))).all()
                    assert [d.business_op_id for d in dispatches] == [op_a]

                # 3. 单租户故障隔离：恢复租户 B 为 ready，同时破坏租户 A 的库身份标记并重建空连接池
                await pool.dispose_all()
                _set_database_comment(platform_admin_url, db_a, None)
                async with platform_factory() as p_sess:
                    row_b = await p_sess.get(Tenant, id_b)
                    assert row_b is not None
                    row_b.lifecycle_status = TenantLifecycleStatus.READY
                    await p_sess.commit()

                iso_summary = await relay_all_ready_tenants_once(platform_factory, registry=registry, engine_pool=pool)
                assert iso_summary.scanned_tenants == 2
                assert iso_summary.failed_tenants == 1
                assert iso_summary.relayed_count == 1

                async with platform_factory() as p_sess:
                    dispatches = (await p_sess.scalars(select(TaskDispatch).order_by(TaskDispatch.id.asc()))).all()
                    assert [d.business_op_id for d in dispatches] == [op_a, op_b]
            finally:
                await pool.dispose_all()
                await platform_engine.dispose()

        _run_async(_scenario())

    _assert_databases_removed(platform_admin_url, (plat_db, db_a, db_b))


def test_tenant_task_context_retries_on_maintenance_and_fails_immediately_on_unavailable(
    platform_admin_url: str,
) -> None:
    """租户任务执行辅助：维护中重试与恢复成功、重试用尽以中文失败，停用/到期/不存在不重试立即失败。"""
    tenant_head = get_tenant_schema_head()
    code_a = _random_tenant_code("exec_a")
    code_b = _random_tenant_code("exec_b")
    id_a = uuid4()
    id_b = uuid4()
    missing_id = uuid4()

    with (
        temporary_platform_database(platform_admin_url) as (plat_db, plat_url),
        _managed_tenant_database(platform_admin_url, tenant_code=code_a, comment=tenant_identity_marker(id_a)) as db_a,
        _managed_tenant_database(platform_admin_url, tenant_code=code_b, comment=tenant_identity_marker(id_b)) as db_b,
    ):

        async def _scenario() -> None:
            platform_engine = create_platform_engine(plat_url)
            platform_factory = create_platform_session_factory(platform_engine)
            pool = TenantEnginePool()
            registry = TaskRegistry()
            body_invocations: list[tuple[UUID, str]] = []

            async def _tenant_job(payload: TaskPayload) -> str:
                assert isinstance(payload, _TenantNotePayloadV1)

                async def _body(t_session: AsyncSession) -> str:
                    existing = await t_session.get(TenantMeta, 1)
                    if existing is None:
                        t_session.add(TenantMeta(id=1, tenant_id=payload.tenant_id, tenant_code=code_a))
                    body_invocations.append((payload.tenant_id, payload.note))
                    return "done"

                return await run_tenant_task_context(payload.tenant_id, _body)

            tenant_task = registry.register(
                name="s2t6.tenant_exec",
                payload_models={1: _TenantNotePayloadV1},
                retry_policy=TaskRetryPolicy(max_retries=2, wait_seconds=0),
                handler=_tenant_job,
            )
            delayed_task = registry.register(
                name="s2t6.tenant_exec_delayed",
                payload_models={1: _TenantNotePayloadV1},
                retry_policy=TaskRetryPolicy(max_retries=2, wait_seconds=60),
                handler=_tenant_job,
            )

            try:
                async with platform_factory() as p_sess:
                    await _seed_tenant_row(
                        p_sess,
                        tenant_id=id_a,
                        code=code_a,
                        lifecycle_status=TenantLifecycleStatus.MAINTENANCE,
                        schema_revision=tenant_head,
                    )
                    await _seed_tenant_row(
                        p_sess,
                        tenant_id=id_b,
                        code=code_b,
                        lifecycle_status=TenantLifecycleStatus.DISABLED,
                        schema_revision=tenant_head,
                    )

                proc_app = create_procrastinate_app(plat_url, registry=registry)
                runtime_ctx = TaskRuntimeContext(platform_session_factory=platform_factory, engine_pool=pool)

                # 直接调用上下文辅助确认维护中抛出可重试的中文错误，不含连接串
                with (
                    bind_task_runtime(runtime_ctx),
                    pytest.raises(TenantTaskMaintenanceError, match="维护中") as maint_exc,
                ):
                    async with open_tenant_task_session(id_a):
                        pass
                assert "postgresql" not in str(maint_exc.value).lower()

                # 1. 租户 A 处于维护中：投递延迟重试任务，执行一次 -> 触发重试（todo, attempts=1）
                async with platform_factory() as p_sess:
                    j_delayed = await defer_platform_task(
                        p_sess,
                        delayed_task,
                        _TenantNotePayloadV1(tenant_id=id_a, note="维护中先重试后恢复"),
                        tenant_id=id_a,
                        business_op_id=uuid4(),
                        meta=_TEST_TASK_META,
                    )
                    await p_sess.commit()
                assert j_delayed.status is DispatchStatus.ENQUEUED
                assert j_delayed.procrastinate_job_id is not None

                with bind_task_runtime(runtime_ctx):
                    async with proc_app.open_async():
                        await proc_app.run_worker_async(
                            queues=["default"],
                            wait=False,
                            listen_notify=False,
                            install_signal_handlers=False,
                        )

                # 断言 j_delayed 在维护中触发了重试（status=todo, attempts=1），未永久失败、未执行任务体
                async with platform_factory() as p_sess:
                    row_delayed = (
                        (
                            await p_sess.execute(
                                text("SELECT status::text AS status, attempts FROM procrastinate_jobs WHERE id = :jid"),
                                {"jid": j_delayed.procrastinate_job_id},
                            )
                        )
                        .mappings()
                        .one()
                    )
                    assert row_delayed["status"] == "todo"
                    assert row_delayed["attempts"] == 1
                    assert body_invocations == []

                    # 将租户 A 恢复为 ready，并把 j_delayed 的 scheduled_at 拨回过去以便立即重试执行
                    tenant_a = await p_sess.get(Tenant, id_a)
                    assert tenant_a is not None
                    tenant_a.lifecycle_status = TenantLifecycleStatus.READY
                    await p_sess.execute(
                        text(
                            "UPDATE procrastinate_jobs SET scheduled_at = NOW() - INTERVAL '1 second' WHERE id = :jid"
                        ),
                        {"jid": j_delayed.procrastinate_job_id},
                    )
                    await p_sess.commit()

                with bind_task_runtime(runtime_ctx):
                    async with proc_app.open_async():
                        await proc_app.run_worker_async(
                            queues=["default"],
                            wait=False,
                            listen_notify=False,
                            install_signal_handlers=False,
                        )

                async with platform_factory() as p_sess:
                    row_delayed_after = (
                        (
                            await p_sess.execute(
                                text("SELECT status::text AS status, attempts FROM procrastinate_jobs WHERE id = :jid"),
                                {"jid": j_delayed.procrastinate_job_id},
                            )
                        )
                        .mappings()
                        .one()
                    )
                    assert row_delayed_after["status"] == "succeeded"
                    assert row_delayed_after["attempts"] == 2
                assert body_invocations == [(id_a, "维护中先重试后恢复")]

                # 2. 租户 A 再次切回维护中，投递 j_exhaust（max_retries=2）至重试用尽 -> failed, attempts=3
                #    同时为停用租户 B、不存在租户分别投递任务 -> 不重试立即 failed, attempts=1
                async with platform_factory() as p_sess:
                    tenant_a = await p_sess.get(Tenant, id_a)
                    assert tenant_a is not None
                    tenant_a.lifecycle_status = TenantLifecycleStatus.MAINTENANCE
                    j_exhaust = await defer_platform_task(
                        p_sess,
                        tenant_task,
                        _TenantNotePayloadV1(tenant_id=id_a, note="持续维护重试用尽"),
                        tenant_id=id_a,
                        business_op_id=uuid4(),
                        meta=_TEST_TASK_META,
                    )
                    j_disabled = await defer_platform_task(
                        p_sess,
                        tenant_task,
                        _TenantNotePayloadV1(tenant_id=id_b, note="停用租户立即失败"),
                        tenant_id=id_b,
                        business_op_id=uuid4(),
                        meta=_TEST_TASK_META,
                    )
                    j_missing = await defer_platform_task(
                        p_sess,
                        tenant_task,
                        _TenantNotePayloadV1(tenant_id=missing_id, note="不存在租户立即失败"),
                        tenant_id=missing_id,
                        business_op_id=uuid4(),
                        meta=_TEST_TASK_META,
                    )
                    await p_sess.commit()

                assert j_exhaust.procrastinate_job_id is not None
                assert j_disabled.procrastinate_job_id is not None
                assert j_missing.procrastinate_job_id is not None

                with bind_task_runtime(runtime_ctx):
                    async with proc_app.open_async():
                        for _ in range(4):
                            await proc_app.run_worker_async(
                                queues=["default"],
                                wait=False,
                                listen_notify=False,
                                install_signal_handlers=False,
                            )

                async with platform_factory() as p_sess:
                    states = {
                        row["id"]: (row["status"], row["attempts"])
                        for row in (
                            await p_sess.execute(
                                text("SELECT id, status::text AS status, attempts FROM procrastinate_jobs")
                            )
                        ).mappings()
                    }
                    # 持续维护中：1 次初试 + 2 次重试 = 3 次后终态失败
                    assert states[j_exhaust.procrastinate_job_id] == ("failed", 3)
                    # 停用与不存在：不可重试，1 次即终态失败
                    assert states[j_disabled.procrastinate_job_id] == ("failed", 1)
                    assert states[j_missing.procrastinate_job_id] == ("failed", 1)

                # 3. 核对各类不可用场景的中文失败原因与 reason 枚举，绝不含敏感信息
                with bind_task_runtime(runtime_ctx):
                    with pytest.raises(TenantTaskUnavailableError, match="租户已停用") as exc_disabled:
                        async with open_tenant_task_session(id_b):
                            pass
                    assert exc_disabled.value.reason is TenantUnavailableReason.DISABLED

                    with pytest.raises(TenantTaskUnavailableError, match="租户不存在") as exc_missing:
                        async with open_tenant_task_session(missing_id):
                            pass
                    assert exc_missing.value.reason is TenantUnavailableReason.NOT_FOUND

                    async with platform_factory() as p_sess:
                        tenant_b = await p_sess.get(Tenant, id_b)
                        assert tenant_b is not None
                        tenant_b.lifecycle_status = TenantLifecycleStatus.READY
                        tenant_b.expires_at = datetime.now(UTC) - timedelta(minutes=5)
                        await p_sess.commit()

                    with pytest.raises(TenantTaskUnavailableError, match="租户已到期") as exc_expired:
                        async with open_tenant_task_session(id_b):
                            pass
                    assert exc_expired.value.reason is TenantUnavailableReason.EXPIRED
            finally:
                await pool.dispose_all()
                await platform_engine.dispose()

        _run_async(_scenario())

    _assert_databases_removed(platform_admin_url, (plat_db, db_a, db_b))


def test_worker_rejects_outdated_platform_schema_and_exits_nonzero_on_subsystem_failure(
    platform_admin_url: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """【PR #67 衔接 + Fail-Fast】平台库版本落后拒绝启动，且任一子循环失败时取消另一侧并非 0 退出。"""
    expected_head = get_platform_schema_head()

    # 1. 平台库版本落后于 head -> python -m app.tasks.worker 以非 0 退出并输出清晰中文原因（不含连接串/口令）
    with temporary_platform_database(platform_admin_url) as (outdated_db, outdated_url):
        sync_engine = create_engine(outdated_url, poolclass=NullPool)
        try:
            with sync_engine.connect() as conn:
                cfg = Config(str(ALEMBIC_INI), ini_section="platform")
                cfg.attributes["connection"] = conn
                command.downgrade(cfg, _PREVIOUS_PLATFORM_REVISION)
        finally:
            sync_engine.dispose()

        env = {
            **os.environ,
            "PLATFORM_DATABASE_URL": outdated_url,
            "TOKEN_SIGNING_KEY": secrets.token_hex(32),
            "CONFIG_ENCRYPTION_KEY": generate_encryption_key(),
            "APP_ENV": "test",
        }
        proc = subprocess.run(
            [sys.executable, "-m", "app.tasks.worker"],
            cwd=BACKEND_DIR,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode != 0
        assert "平台库迁移版本与代码不符" in proc.stderr
        assert _PREVIOUS_PLATFORM_REVISION in proc.stderr
        assert expected_head in proc.stderr
        assert "postgresql" not in proc.stderr.lower()
        assert outdated_url not in proc.stderr

    _assert_databases_removed(platform_admin_url, (outdated_db,))

    # 2. 任一子循环异常或意外退出时：取消另一侧、清理资源、run_worker_async 抛 WorkerSubsystemError 且 main() 返回非 0
    with temporary_platform_database(platform_admin_url) as (plat_db, plat_url):
        settings = Settings(
            platform_database_url=SecretStr(plat_url),
            token_signing_key=SecretStr(secrets.token_hex(32)),
            config_encryption_key=SecretStr(generate_encryption_key()),
            app_env=AppEnv.TEST,
            file_storage_root=TEST_STORAGE_ROOT,
        )
        secret_exc_sentinel = "SECRET_SUBSYSTEM_ERR_SENTINEL_5129"

        # 2a. 发件箱转交循环异常 -> 取消 Procrastinate worker，抛 WorkerSubsystemError
        async def _verify_relay_failure_cancels_worker() -> None:
            worker_cancelled = False

            async def _fake_worker(_proc_app: object, *, concurrency: int, **_kwargs: object) -> None:
                nonlocal worker_cancelled
                _ = concurrency
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    worker_cancelled = True
                    raise

            async def _boom_relay(*_args: object, **_kwargs: object) -> None:
                await asyncio.sleep(0.05)
                raise RuntimeError(secret_exc_sentinel)

            with monkeypatch.context() as patch_ctx:
                patch_ctx.setattr(worker_module, "_run_procrastinate_worker", _fake_worker)
                patch_ctx.setattr(worker_module, "run_outbox_relay_loop", _boom_relay)
                with pytest.raises(WorkerSubsystemError, match="发件箱转交循环 异常退出") as exc_info:
                    await run_worker_async(settings, install_signal_handlers=False)
                assert secret_exc_sentinel not in str(exc_info.value)
                assert worker_cancelled is True

        _run_async(_verify_relay_failure_cancels_worker())

        # 2b. Procrastinate worker 异常（及意外正常结束） -> 取消发件箱转交循环，抛 WorkerSubsystemError
        async def _verify_worker_failure_cancels_relay() -> None:
            relay_cancelled = False

            async def _boom_worker(_proc_app: object, *, concurrency: int, **_kwargs: object) -> None:
                _ = concurrency
                await asyncio.sleep(0.05)
                raise RuntimeError(secret_exc_sentinel)

            async def _fake_relay(*_args: object, **_kwargs: object) -> None:
                nonlocal relay_cancelled
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    relay_cancelled = True
                    raise

            with monkeypatch.context() as patch_ctx:
                patch_ctx.setattr(worker_module, "_run_procrastinate_worker", _boom_worker)
                patch_ctx.setattr(worker_module, "run_outbox_relay_loop", _fake_relay)
                with pytest.raises(WorkerSubsystemError, match="Procrastinate worker 异常退出") as exc_info:
                    await run_worker_async(settings, install_signal_handlers=False)
                assert secret_exc_sentinel not in str(exc_info.value)
                assert relay_cancelled is True

        _run_async(_verify_worker_failure_cancels_relay())

        # 2c. 通过 main() 入口验证：子循环意外提前返回同样返回非 0 退出码并输出中文原因
        async def _early_exit_worker(_proc_app: object, *, concurrency: int, **_kwargs: object) -> None:
            _ = concurrency
            await asyncio.sleep(0.02)

        async def _waiting_relay(*_args: object, **_kwargs: object) -> None:
            await asyncio.Event().wait()

        with monkeypatch.context() as patch_ctx:
            patch_ctx.setenv("PLATFORM_DATABASE_URL", plat_url)
            patch_ctx.setenv("TOKEN_SIGNING_KEY", secrets.token_hex(32))
            patch_ctx.setenv("CONFIG_ENCRYPTION_KEY", generate_encryption_key())
            patch_ctx.setenv("APP_ENV", "test")
            patch_ctx.setattr(worker_module, "_run_procrastinate_worker", _early_exit_worker)
            patch_ctx.setattr(worker_module, "run_outbox_relay_loop", _waiting_relay)
            capsys.readouterr()
            exit_code = worker_module.main([])
            captured = capsys.readouterr()
            assert exit_code != 0
            assert "Procrastinate worker 意外结束" in captured.err
            assert plat_url not in captured.err

        # 2d. 不可达平台库 URL 含口令哨兵 -> 非 0 退出且绝不泄露口令
        secret_pw = "super_secret_worker_pw_9911"
        with monkeypatch.context() as patch_ctx:
            patch_ctx.setenv("PLATFORM_DATABASE_URL", f"postgresql+psycopg://postgres:{secret_pw}@127.0.0.1:1/postgres")
            patch_ctx.setenv("TOKEN_SIGNING_KEY", secrets.token_hex(32))
            patch_ctx.setenv("CONFIG_ENCRYPTION_KEY", generate_encryption_key())
            patch_ctx.setenv("APP_ENV", "test")
            capsys.readouterr()
            exit_code = worker_module.main([])
            captured = capsys.readouterr()
            assert exit_code != 0
            assert "worker 启动或运行失败" in captured.err
            assert secret_pw not in captured.err

    _assert_databases_removed(platform_admin_url, (plat_db,))


def test_worker_runs_procrastinate_and_outbox_relay_concurrently_end_to_end(
    platform_admin_url: str,
) -> None:
    """端到端验收：run_worker_async 同事件循环并发运行发件箱转交循环与 Procrastinate worker，自动转交并执行租户任务。"""
    tenant_head = get_tenant_schema_head()
    code_a = _random_tenant_code("live_a")
    id_a = uuid4()

    with (
        temporary_platform_database(platform_admin_url) as (plat_db, plat_url),
        _managed_tenant_database(platform_admin_url, tenant_code=code_a, comment=tenant_identity_marker(id_a)) as db_a,
    ):

        async def _scenario() -> None:
            platform_engine = create_platform_engine(plat_url)
            platform_factory = create_platform_session_factory(platform_engine)
            pool = TenantEnginePool()
            registry = TaskRegistry()
            done_event = asyncio.Event()
            observed: list[tuple[UUID, str]] = []

            async def _live_handler(payload: TaskPayload) -> str:
                assert isinstance(payload, _TenantNotePayloadV1)

                async def _body(t_session: AsyncSession) -> str:
                    t_session.add(TenantMeta(id=1, tenant_id=payload.tenant_id, tenant_code=code_a))
                    observed.append((payload.tenant_id, payload.note))
                    return "live_ok"

                res = await run_tenant_task_context(payload.tenant_id, _body)
                done_event.set()
                return res

            live_task = registry.register(
                name="s2t6.live_concurrent",
                payload_models={1: _TenantNotePayloadV1},
                retry_policy=TaskRetryPolicy(max_retries=1, wait_seconds=0),
                handler=_live_handler,
            )

            settings = Settings(
                platform_database_url=SecretStr(plat_url),
                token_signing_key=SecretStr(secrets.token_hex(32)),
                config_encryption_key=SecretStr(generate_encryption_key()),
                app_env=AppEnv.TEST,
                file_storage_root=TEST_STORAGE_ROOT,
            )

            try:
                async with platform_factory() as p_sess:
                    await _seed_tenant_row(p_sess, tenant_id=id_a, code=code_a, schema_revision=tenant_head)

                op_id = uuid4()
                async with (
                    platform_factory() as p_sess,
                    open_tenant_session(id_a, platform_session=p_sess, engine_pool=pool) as t_sess,
                ):
                    await enqueue_tenant_task(
                        t_sess,
                        live_task,
                        _TenantNotePayloadV1(tenant_id=id_a, note="并发 worker 自动转交执行"),
                        business_op_id=op_id,
                        meta=_TEST_TASK_META,
                    )
                    await t_sess.commit()

                runner = asyncio.create_task(
                    run_worker_async(
                        settings,
                        registry=registry,
                        concurrency=1,
                        relay_interval_seconds=0.1,
                        install_signal_handlers=False,
                    )
                )
                try:
                    await asyncio.wait_for(done_event.wait(), timeout=10.0)
                finally:
                    runner.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await runner

                assert observed == [(id_a, "并发 worker 自动转交执行")]
                async with (
                    platform_factory() as p_sess,
                    open_tenant_session(id_a, platform_session=p_sess, engine_pool=pool) as t_sess,
                ):
                    row = await t_sess.scalar(select(TenantOutbox).where(TenantOutbox.business_op_id == op_id))
                    assert row is not None
                    assert row.relayed_at is not None
                    meta = await t_sess.get(TenantMeta, 1)
                    assert meta is not None
                    assert meta.tenant_code == code_a
            finally:
                await pool.dispose_all()
                await platform_engine.dispose()

        _run_async(_scenario())

    _assert_databases_removed(platform_admin_url, (plat_db, db_a))


def test_cross_tenant_payload_and_non_tenant_payload_rejected_without_side_effects(
    platform_admin_url: str,
) -> None:
    """【跨租户回归】A 发件箱混入 tenant_id=B 或非 TenantTaskPayload 均按毒行拒投且 B 零副作用；派发触库前强校验。"""
    tenant_head = get_tenant_schema_head()
    code_a = _random_tenant_code("xten_a")
    code_b = _random_tenant_code("xten_b")
    id_a = uuid4()
    id_b = uuid4()

    with (
        temporary_platform_database(platform_admin_url) as (plat_db, plat_url),
        _managed_tenant_database(platform_admin_url, tenant_code=code_a, comment=tenant_identity_marker(id_a)) as db_a,
        _managed_tenant_database(platform_admin_url, tenant_code=code_b, comment=tenant_identity_marker(id_b)) as db_b,
    ):

        async def _scenario() -> None:
            platform_engine = create_platform_engine(plat_url)
            platform_factory = create_platform_session_factory(platform_engine)
            pool = TenantEnginePool()
            registry = TaskRegistry()
            executed_tenants: list[UUID] = []

            async def _handle_tenant(payload: TaskPayload) -> str:
                assert isinstance(payload, _TenantNotePayloadV1)

                async def _write(t_session: AsyncSession) -> str:
                    t_session.add(
                        TenantMeta(
                            id=1,
                            tenant_id=payload.tenant_id,
                            tenant_code=code_a if payload.tenant_id == id_a else code_b,
                        )
                    )
                    executed_tenants.append(payload.tenant_id)
                    return "ok"

                return await run_tenant_task_context(payload.tenant_id, _write)

            async def _handle_plain(payload: TaskPayload) -> str:
                _ = payload
                return "plain"

            tenant_task = registry.register(
                name="s2t6.cross_tenant_guard",
                payload_models={1: _TenantNotePayloadV1},
                retry_policy=NO_RETRY,
                handler=_handle_tenant,
            )
            plain_task = registry.register(
                name="s2t6.plain_non_tenant",
                payload_models={1: _PlainPlatformPayloadV1},
                retry_policy=NO_RETRY,
                handler=_handle_plain,
            )

            try:
                async with platform_factory() as p_sess:
                    await _seed_tenant_row(p_sess, tenant_id=id_a, code=code_a, schema_revision=tenant_head)
                    await _seed_tenant_row(p_sess, tenant_id=id_b, code=code_b, schema_revision=tenant_head)

                # 1. defer_platform_task 对 TenantTaskPayload(A) 传入 tenant_id=B 或 None 均在触库前报错
                async with platform_factory() as p_sess:
                    with pytest.raises(ValueError, match="不一致"):
                        await defer_platform_task(
                            p_sess,
                            tenant_task,
                            _TenantNotePayloadV1(tenant_id=id_a, note="跨租户派发"),
                            tenant_id=id_b,
                            business_op_id=uuid4(),
                            meta=_TEST_TASK_META,
                        )
                    with pytest.raises(ValueError, match="None"):
                        await defer_platform_task(
                            p_sess,
                            tenant_task,
                            _TenantNotePayloadV1(tenant_id=id_a, note="空租户派发"),
                            tenant_id=None,
                            business_op_id=uuid4(),
                            meta=_TEST_TASK_META,
                        )
                    assert await p_sess.scalar(select(func.count()).select_from(TaskDispatch)) == 0
                    assert await p_sess.scalar(text("SELECT COUNT(*) FROM procrastinate_jobs")) == 0
                    await p_sess.rollback()

                # 2. A 发件箱依次写入：[tenant_id=B 的行, 普通 TaskPayload 行, A 的合法行]
                op_cross = uuid4()
                op_plain = uuid4()
                op_valid = uuid4()
                async with (
                    platform_factory() as p_sess,
                    open_tenant_session(id_a, platform_session=p_sess, engine_pool=pool) as sess_a,
                ):
                    await enqueue_tenant_task(
                        sess_a,
                        tenant_task,
                        _TenantNotePayloadV1(tenant_id=id_b, note="企图跨租户写B"),
                        business_op_id=op_cross,
                        meta=_TEST_TASK_META,
                    )
                    await enqueue_tenant_task(
                        sess_a,
                        plain_task,
                        _PlainPlatformPayloadV1(note="非租户载荷"),
                        business_op_id=op_plain,
                        meta=_TEST_TASK_META,
                    )
                    await enqueue_tenant_task(
                        sess_a,
                        tenant_task,
                        _TenantNotePayloadV1(tenant_id=id_a, note="A的合法行"),
                        business_op_id=op_valid,
                        meta=_TEST_TASK_META,
                    )
                    await sess_a.commit()

                summary = await relay_all_ready_tenants_once(
                    platform_factory,
                    registry=registry,
                    engine_pool=pool,
                )
                assert summary.scanned_tenants == 2
                assert summary.rejected_count == 2
                assert summary.relayed_count == 1
                assert summary.failed_tenants == 0

                # 断言平台库仅有 A 的合法行登记与入队
                async with platform_factory() as p_sess:
                    dispatches = (await p_sess.scalars(select(TaskDispatch))).all()
                    assert len(dispatches) == 1
                    assert dispatches[0].tenant_id == id_a
                    assert dispatches[0].business_op_id == op_valid
                    assert await p_sess.scalar(text("SELECT COUNT(*) FROM procrastinate_jobs")) == 1

                # 断言 A 发件箱前两行均按毒行记录中文错误且未转交，第三行已转交
                async with (
                    platform_factory() as p_sess,
                    open_tenant_session(id_a, platform_session=p_sess, engine_pool=pool) as sess_a,
                ):
                    rows = (await sess_a.scalars(select(TenantOutbox).order_by(TenantOutbox.id.asc()))).all()
                    assert len(rows) == 3
                    assert rows[0].business_op_id == op_cross
                    assert rows[0].relayed_at is None
                    assert rows[0].attempt_count == 1
                    assert rows[0].last_error is not None
                    assert "来源租户不一致" in rows[0].last_error
                    assert str(id_b) not in rows[0].last_error

                    assert rows[1].business_op_id == op_plain
                    assert rows[1].relayed_at is None
                    assert rows[1].attempt_count == 1
                    assert rows[1].last_error is not None
                    assert "TenantTaskPayload" in rows[1].last_error

                    assert rows[2].business_op_id == op_valid
                    assert rows[2].relayed_at is not None

                # 运行真实 Procrastinate worker 消费：仅 A 执行，B 库零副作用
                proc_app = create_procrastinate_app(plat_url, registry=registry)
                runtime_ctx = TaskRuntimeContext(platform_session_factory=platform_factory, engine_pool=pool)
                with bind_task_runtime(runtime_ctx):
                    async with proc_app.open_async():
                        await proc_app.run_worker_async(
                            queues=["default"],
                            wait=False,
                            listen_notify=False,
                            install_signal_handlers=False,
                        )

                assert executed_tenants == [id_a]
                async with platform_factory() as p_sess:
                    async with open_tenant_session(id_a, platform_session=p_sess, engine_pool=pool) as sess_a:
                        assert await sess_a.get(TenantMeta, 1) is not None
                    async with open_tenant_session(id_b, platform_session=p_sess, engine_pool=pool) as sess_b:
                        assert await sess_b.get(TenantMeta, 1) is None
            finally:
                await pool.dispose_all()
                await platform_engine.dispose()

        _run_async(_scenario())

    _assert_databases_removed(platform_admin_url, (plat_db, db_a, db_b))


@pytest.mark.parametrize("transition", ["maintenance", "disabled", "outdated_schema", "expired_clock"])
def test_per_row_admission_recheck_stops_new_dispatches_mid_page_and_resumes_cleanly(
    platform_admin_url: str,
    *,
    transition: str,
) -> None:
    """【高危回归】同页第 1 行提交后租户切为维护/停用/版本落后/到期，第 2 行立即停投且 B 照常转交，恢复后补投。"""
    tenant_head = get_tenant_schema_head()
    code_a = _random_tenant_code(f"mid_{transition[:3]}_a")
    code_b = _random_tenant_code(f"mid_{transition[:3]}_b")
    id_a = uuid4()
    id_b = uuid4()

    with (
        temporary_platform_database(platform_admin_url) as (plat_db, plat_url),
        _managed_tenant_database(platform_admin_url, tenant_code=code_a, comment=tenant_identity_marker(id_a)) as db_a,
        _managed_tenant_database(platform_admin_url, tenant_code=code_b, comment=tenant_identity_marker(id_b)) as db_b,
    ):

        async def _scenario() -> None:
            platform_engine = create_platform_engine(plat_url)
            platform_factory = create_platform_session_factory(platform_engine)
            pool = TenantEnginePool()
            registry = TaskRegistry()

            async def _noop(payload: TaskPayload) -> None:
                _ = payload

            task = registry.register(
                name="s2t6.mid_page_admission",
                payload_models={1: _TenantNotePayloadV1},
                retry_policy=NO_RETRY,
                handler=_noop,
            )

            base_now = datetime.now(UTC)
            current_now = base_now
            expires_at = base_now + timedelta(minutes=10) if transition == "expired_clock" else None

            def _clock() -> datetime:
                return current_now

            try:
                async with platform_factory() as p_sess:
                    await _seed_tenant_row(
                        p_sess,
                        tenant_id=id_a,
                        code=code_a,
                        schema_revision=tenant_head,
                        expires_at=expires_at,
                    )
                    await _seed_tenant_row(p_sess, tenant_id=id_b, code=code_b, schema_revision=tenant_head)

                op_a1, op_a2, op_b1 = uuid4(), uuid4(), uuid4()
                async with platform_factory() as p_sess:
                    async with open_tenant_session(id_a, platform_session=p_sess, engine_pool=pool) as sess_a:
                        await enqueue_tenant_task(
                            sess_a,
                            task,
                            _TenantNotePayloadV1(tenant_id=id_a, note="A-1"),
                            business_op_id=op_a1,
                            meta=_TEST_TASK_META,
                        )
                        await enqueue_tenant_task(
                            sess_a,
                            task,
                            _TenantNotePayloadV1(tenant_id=id_a, note="A-2"),
                            business_op_id=op_a2,
                            meta=_TEST_TASK_META,
                        )
                        await sess_a.commit()
                    async with open_tenant_session(id_b, platform_session=p_sess, engine_pool=pool) as sess_b:
                        await enqueue_tenant_task(
                            sess_b,
                            task,
                            _TenantNotePayloadV1(tenant_id=id_b, note="B-1"),
                            business_op_id=op_b1,
                            meta=_TEST_TASK_META,
                        )
                        await sess_b.commit()

                async def _hook_mark_relayed(
                    tenant_session: AsyncSession,
                    row: TenantOutbox,
                    relayed_at: datetime,
                ) -> None:
                    nonlocal current_now
                    await mark_outbox_row_relayed(tenant_session, row, relayed_at)
                    if row.business_op_id == op_a1:
                        if transition == "expired_clock":
                            current_now = base_now + timedelta(minutes=15)
                        else:
                            async with platform_factory() as mut_sess:
                                tenant_a = await mut_sess.get(Tenant, id_a)
                                assert tenant_a is not None
                                if transition == "maintenance":
                                    tenant_a.lifecycle_status = TenantLifecycleStatus.MAINTENANCE
                                elif transition == "disabled":
                                    tenant_a.lifecycle_status = TenantLifecycleStatus.DISABLED
                                elif transition == "outdated_schema":
                                    tenant_a.schema_revision = "outdated_rev"
                                await mut_sess.commit()

                summary = await relay_all_ready_tenants_once(
                    platform_factory,
                    registry=registry,
                    engine_pool=pool,
                    batch_size=10,
                    mark_relayed=_hook_mark_relayed,
                    now_fn=_clock,
                )
                assert summary.scanned_tenants == 2
                assert summary.relayed_count == 2  # A-1 与 B-1
                assert summary.paused_tenants == 1
                assert summary.failed_tenants == 0

                async with platform_factory() as p_sess:
                    dispatched_ops = set(await p_sess.scalars(select(TaskDispatch.business_op_id)))
                    assert dispatched_ops == {op_a1, op_b1}
                    assert op_a2 not in dispatched_ops
                    assert await p_sess.scalar(text("SELECT COUNT(*) FROM procrastinate_jobs")) == 2

                # 恢复租户 A 为 ready / 最新库版本 / 未到期后再次运行转交 -> A-2 只入队一次并成功补标
                async with platform_factory() as p_sess:
                    tenant_a = await p_sess.get(Tenant, id_a)
                    assert tenant_a is not None
                    tenant_a.lifecycle_status = TenantLifecycleStatus.READY
                    tenant_a.schema_revision = tenant_head
                    tenant_a.expires_at = None
                    await p_sess.commit()

                async with (
                    platform_factory() as p_sess,
                    open_tenant_session(id_a, platform_session=p_sess, engine_pool=pool) as sess_a,
                ):
                    row_a2 = await sess_a.scalar(select(TenantOutbox).where(TenantOutbox.business_op_id == op_a2))
                    assert row_a2 is not None
                    assert row_a2.relayed_at is None
                    assert row_a2.attempt_count == 0

                resume_summary = await relay_all_ready_tenants_once(
                    platform_factory,
                    registry=registry,
                    engine_pool=pool,
                    batch_size=10,
                    now_fn=_clock,
                )
                assert resume_summary.relayed_count == 1
                assert resume_summary.paused_tenants == 0

                async with platform_factory() as p_sess:
                    dispatched_ops = set(await p_sess.scalars(select(TaskDispatch.business_op_id)))
                    assert dispatched_ops == {op_a1, op_a2, op_b1}
                    assert await p_sess.scalar(text("SELECT COUNT(*) FROM procrastinate_jobs")) == 3

                async with (
                    platform_factory() as p_sess,
                    open_tenant_session(id_a, platform_session=p_sess, engine_pool=pool) as sess_a,
                ):
                    row_a2_after = await sess_a.scalar(select(TenantOutbox).where(TenantOutbox.business_op_id == op_a2))
                    assert row_a2_after is not None
                    assert row_a2_after.relayed_at is not None
                    assert row_a2_after.attempt_count == 1
            finally:
                await pool.dispose_all()
                await platform_engine.dispose()

        _run_async(_scenario())

    _assert_databases_removed(platform_admin_url, (plat_db, db_a, db_b))


def test_finite_max_id_bound_prevents_continuous_writer_from_starving_other_tenant(
    platform_admin_url: str,
) -> None:
    """【高危回归】单轮扫描固定 max_id 上限：A 边转交边持续写入时本轮有限结束且 B 照常转交，A 新增行在下一轮转交。"""
    tenant_head = get_tenant_schema_head()
    code_a = _random_tenant_code("fair_a")
    code_b = _random_tenant_code("fair_b")
    id_a = uuid4()
    id_b = uuid4()

    with (
        temporary_platform_database(platform_admin_url) as (plat_db, plat_url),
        _managed_tenant_database(platform_admin_url, tenant_code=code_a, comment=tenant_identity_marker(id_a)) as db_a,
        _managed_tenant_database(platform_admin_url, tenant_code=code_b, comment=tenant_identity_marker(id_b)) as db_b,
    ):

        async def _scenario() -> None:
            platform_engine = create_platform_engine(plat_url)
            platform_factory = create_platform_session_factory(platform_engine)
            pool = TenantEnginePool()
            registry = TaskRegistry()

            async def _noop(payload: TaskPayload) -> None:
                _ = payload

            task = registry.register(
                name="s2t6.fairness",
                payload_models={1: _TenantNotePayloadV1},
                retry_policy=NO_RETRY,
                handler=_noop,
            )

            try:
                async with platform_factory() as p_sess:
                    await _seed_tenant_row(p_sess, tenant_id=id_a, code=code_a, schema_revision=tenant_head)
                    await _seed_tenant_row(p_sess, tenant_id=id_b, code=code_b, schema_revision=tenant_head)

                initial_a_ops = [uuid4() for _ in range(3)]
                op_b = uuid4()
                appended_a_ops: list[UUID] = []

                async with platform_factory() as p_sess:
                    async with open_tenant_session(id_a, platform_session=p_sess, engine_pool=pool) as sess_a:
                        for idx, op_id in enumerate(initial_a_ops):
                            await enqueue_tenant_task(
                                sess_a,
                                task,
                                _TenantNotePayloadV1(tenant_id=id_a, note=f"A初始-{idx}"),
                                business_op_id=op_id,
                                meta=_TEST_TASK_META,
                            )
                        await sess_a.commit()
                    async with open_tenant_session(id_b, platform_session=p_sess, engine_pool=pool) as sess_b:
                        await enqueue_tenant_task(
                            sess_b,
                            task,
                            _TenantNotePayloadV1(tenant_id=id_b, note="B积压"),
                            business_op_id=op_b,
                            meta=_TEST_TASK_META,
                        )
                        await sess_b.commit()

                # 钩子：A 每处理 1 行就在独立会话向 A 追加 1 条新发件箱行，若无 max_id 上限将无限追赶
                async def _append_while_relaying(
                    tenant_session: AsyncSession,
                    row: TenantOutbox,
                    relayed_at: datetime,
                ) -> None:
                    await mark_outbox_row_relayed(tenant_session, row, relayed_at)
                    if row.business_op_id in initial_a_ops:
                        new_op = uuid4()
                        appended_a_ops.append(new_op)
                        async with (
                            platform_factory() as p_append,
                            open_tenant_session(id_a, platform_session=p_append, engine_pool=pool) as s_append,
                        ):
                            await enqueue_tenant_task(
                                s_append,
                                task,
                                _TenantNotePayloadV1(tenant_id=id_a, note=f"A新增-{len(appended_a_ops)}"),
                                business_op_id=new_op,
                                meta=_TEST_TASK_META,
                            )
                            await s_append.commit()

                round1 = await relay_all_ready_tenants_once(
                    platform_factory,
                    registry=registry,
                    engine_pool=pool,
                    batch_size=2,
                    mark_relayed=_append_while_relaying,
                )
                assert len(appended_a_ops) == 3
                assert round1.scanned_tenants == 2
                assert round1.relayed_count == 4  # A 初始 3 条 + B 积压 1 条
                assert round1.failed_tenants == 0

                async with platform_factory() as p_sess:
                    ops_after_r1 = set(await p_sess.scalars(select(TaskDispatch.business_op_id)))
                    assert ops_after_r1 == {*initial_a_ops, op_b}
                    assert ops_after_r1.isdisjoint(set(appended_a_ops))

                # 第 2 轮把第 1 轮期间新增的 3 条全部转交
                round2 = await relay_all_ready_tenants_once(
                    platform_factory,
                    registry=registry,
                    engine_pool=pool,
                    batch_size=2,
                )
                assert round2.relayed_count == 3
                async with platform_factory() as p_sess:
                    ops_after_r2 = set(await p_sess.scalars(select(TaskDispatch.business_op_id)))
                    assert ops_after_r2 == {*initial_a_ops, *appended_a_ops, op_b}
                    assert await p_sess.scalar(text("SELECT COUNT(*) FROM procrastinate_jobs")) == 7
            finally:
                await pool.dispose_all()
                await platform_engine.dispose()

        _run_async(_scenario())

    _assert_databases_removed(platform_admin_url, (plat_db, db_a, db_b))


@pytest.mark.parametrize("relay_mode", ["exception", "early_return"])
def test_worker_fault_exit_bounds_inflight_job_drain_cancels_handler_and_exits_nonzero(
    platform_admin_url: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *,
    relay_mode: str,
) -> None:
    """【高危回归】在途真实作业阻塞时，转交循环异常或提前返回必须在有限窗口内取消作业、注销 worker 并非 0 退出。"""
    secret_relay_sentinel = "SECRET_RELAY_FAULT_8821"

    with temporary_platform_database(platform_admin_url) as (plat_db, plat_url):
        started_event = asyncio.Event()
        cancelled_event = asyncio.Event()
        cleanup_completed = False
        registry = TaskRegistry()

        async def _blocking_handler(payload: TaskPayload) -> str:
            nonlocal cleanup_completed
            _ = payload
            started_event.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled_event.set()
                cleanup_completed = True
                raise
            return "unreachable"

        blocking_task = registry.register(
            name="s2t6.blocking_drain",
            payload_models={1: _PlainPlatformPayloadV1},
            retry_policy=NO_RETRY,
            handler=_blocking_handler,
        )

        async def _seed_blocking_job() -> None:
            engine = create_platform_engine(plat_url)
            factory = create_platform_session_factory(engine)
            try:
                async with factory() as p_sess:
                    await defer_platform_task(
                        p_sess,
                        blocking_task,
                        _PlainPlatformPayloadV1(note="阻塞在途作业"),
                        tenant_id=None,
                        business_op_id=uuid4(),
                        meta=_TEST_TASK_META,
                    )
                    await p_sess.commit()
            finally:
                await engine.dispose()

        _run_async(_seed_blocking_job())

        async def _faulty_relay(*_args: object, **_kwargs: object) -> None:
            await asyncio.wait_for(started_event.wait(), timeout=5.0)
            if relay_mode == "exception":
                raise RuntimeError(secret_relay_sentinel)
            return

        settings = Settings(
            platform_database_url=SecretStr(plat_url),
            token_signing_key=SecretStr(secrets.token_hex(32)),
            config_encryption_key=SecretStr(generate_encryption_key()),
            app_env=AppEnv.TEST,
            file_storage_root=TEST_STORAGE_ROOT,
        )

        # 通过 main() 入口验证：在有限超时内取消在途作业、注销 worker、输出中文错误且不泄露敏感信息，返回非 0
        async def _run_with_short_drain(_settings: Settings) -> None:
            await asyncio.wait_for(
                run_worker_async(
                    _settings,
                    registry=registry,
                    concurrency=1,
                    fault_shutdown_timeout=0.3,
                    install_signal_handlers=False,
                ),
                timeout=8.0,
            )

        with monkeypatch.context() as patch_ctx:
            patch_ctx.setenv("PLATFORM_DATABASE_URL", plat_url)
            patch_ctx.setenv("TOKEN_SIGNING_KEY", secrets.token_hex(32))
            patch_ctx.setenv("CONFIG_ENCRYPTION_KEY", generate_encryption_key())
            patch_ctx.setenv("APP_ENV", "test")
            patch_ctx.setattr(worker_module, "run_outbox_relay_loop", _faulty_relay)
            patch_ctx.setattr(worker_module, "run_worker_async", _run_with_short_drain)
            capsys.readouterr()
            exit_code = worker_module.main([])
            captured = capsys.readouterr()

        assert exit_code != 0
        assert started_event.is_set()
        assert cancelled_event.is_set()
        assert cleanup_completed is True
        expected_msg = "发件箱转交循环 异常退出" if relay_mode == "exception" else "发件箱转交循环 意外结束"
        assert expected_msg in captured.err
        combined_output = f"{captured.out}\n{captured.err}"
        assert secret_relay_sentinel not in combined_output
        assert plat_url not in combined_output
        assert "postgresql" not in combined_output.lower()

        # 确认 worker 已从 procrastinate_workers 干净注销
        async def _assert_worker_unregistered() -> None:
            engine = create_platform_engine(plat_url)
            factory = create_platform_session_factory(engine)
            try:
                async with factory() as p_sess:
                    worker_count = await p_sess.scalar(text("SELECT COUNT(*) FROM procrastinate_workers"))
                    assert worker_count == 0
            finally:
                await engine.dispose()

        _run_async(_assert_worker_unregistered())

        # 同时核对 run_worker_async 拒绝非正数或无限大的 fault_shutdown_timeout
        with pytest.raises(ValueError, match="fault_shutdown_timeout"):
            _run_async(run_worker_async(settings, fault_shutdown_timeout=0.0, install_signal_handlers=False))
        with pytest.raises(ValueError, match="fault_shutdown_timeout"):
            _run_async(run_worker_async(settings, fault_shutdown_timeout=float("inf"), install_signal_handlers=False))

    _assert_databases_removed(platform_admin_url, (plat_db,))


def test_worker_normal_sigterm_allows_inflight_no_retry_job_to_finish_beyond_fault_timeout(
    platform_admin_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """【正常停机对照回归】短故障超时下收到正常 SIGTERM，超故障窗口完成的 NO_RETRY 作业必须成功并返回 0。"""
    with temporary_platform_database(platform_admin_url) as (plat_db, plat_url):
        started_flag = threading.Event()
        was_cancelled = False
        attempts_seen = 0
        handler_loop: asyncio.AbstractEventLoop | None = None
        release_event: asyncio.Event | None = None
        registry = TaskRegistry()

        async def _graceful_handler(payload: TaskPayload) -> str:
            nonlocal was_cancelled, attempts_seen, handler_loop, release_event
            _ = payload
            attempts_seen += 1
            handler_loop = asyncio.get_running_loop()
            release_event = asyncio.Event()
            started_flag.set()
            try:
                await release_event.wait()
            except asyncio.CancelledError:
                was_cancelled = True
                raise
            return "graceful_ok"

        graceful_task = registry.register(
            name="s2t6.normal_sigterm_no_retry",
            payload_models={1: _PlainPlatformPayloadV1},
            retry_policy=NO_RETRY,
            handler=_graceful_handler,
        )

        async def _seed_job() -> int:
            engine = create_platform_engine(plat_url)
            factory = create_platform_session_factory(engine)
            try:
                async with factory() as p_sess:
                    res = await defer_platform_task(
                        p_sess,
                        graceful_task,
                        _PlainPlatformPayloadV1(note="正常停机完整执行"),
                        tenant_id=None,
                        business_op_id=uuid4(),
                        meta=_TEST_TASK_META,
                    )
                    await p_sess.commit()
                    assert res.procrastinate_job_id is not None
                    return res.procrastinate_job_id
            finally:
                await engine.dispose()

        job_id = _run_async(_seed_job())

        thread_errors: list[BaseException] = []

        def _send_sigterm_then_release_after_fault_timeout() -> None:
            try:
                if not started_flag.wait(timeout=8.0):
                    raise TimeoutError("等待在途 NO_RETRY 作业启动超时")
                os.kill(os.getpid(), signal.SIGTERM)
                # 刻意等待 0.6s（远超 fault_shutdown_timeout=0.2s）后再放行，验证正常停机不强行截断在途作业
                time.sleep(0.6)
                assert handler_loop is not None
                assert release_event is not None
                handler_loop.call_soon_threadsafe(release_event.set)
            except BaseException as exc:
                thread_errors.append(exc)

        driver_thread = threading.Thread(target=_send_sigterm_then_release_after_fault_timeout, daemon=True)
        driver_thread.start()

        async def _run_with_real_signals(_settings: Settings) -> None:
            await asyncio.wait_for(
                run_worker_async(
                    _settings,
                    registry=registry,
                    concurrency=1,
                    relay_interval_seconds=0.5,
                    fault_shutdown_timeout=0.2,
                    install_signal_handlers=True,
                ),
                timeout=10.0,
            )

        with monkeypatch.context() as patch_ctx:
            patch_ctx.setenv("PLATFORM_DATABASE_URL", plat_url)
            patch_ctx.setenv("TOKEN_SIGNING_KEY", secrets.token_hex(32))
            patch_ctx.setenv("CONFIG_ENCRYPTION_KEY", generate_encryption_key())
            patch_ctx.setenv("APP_ENV", "test")
            patch_ctx.setattr(worker_module, "run_worker_async", _run_with_real_signals)
            exit_code = worker_module.main([])

        driver_thread.join(timeout=5.0)
        assert thread_errors == []
        assert exit_code == 0
        assert was_cancelled is False
        assert attempts_seen == 1

        async def _assert_job_succeeded_and_worker_unregistered() -> None:
            engine = create_platform_engine(plat_url)
            factory = create_platform_session_factory(engine)
            try:
                async with factory() as p_sess:
                    job_row = (
                        (
                            await p_sess.execute(
                                text("SELECT status::text AS status, attempts FROM procrastinate_jobs WHERE id = :jid"),
                                {"jid": job_id},
                            )
                        )
                        .mappings()
                        .one()
                    )
                    assert job_row["status"] == "succeeded"
                    assert job_row["attempts"] == 1
                    worker_count = await p_sess.scalar(text("SELECT COUNT(*) FROM procrastinate_workers"))
                    assert worker_count == 0
            finally:
                await engine.dispose()

        _run_async(_assert_job_succeeded_and_worker_unregistered())

    _assert_databases_removed(platform_admin_url, (plat_db,))


def test_worker_normal_sigterm_stops_claiming_new_jobs_while_relay_cleanup_is_pending(
    platform_admin_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """【正常停机停领回归】SIGTERM 后在 relay 清理尚未完成前新入队的 2 号作业绝不被领取，1 号作业完成且返回 0。"""
    with temporary_platform_database(platform_admin_url) as (plat_db, plat_url):
        job1_started = threading.Event()
        relay_cleanup_started = threading.Event()
        job1_cancelled = False
        executed_notes: list[str] = []
        job1_loop: asyncio.AbstractEventLoop | None = None
        job1_release: asyncio.Event | None = None
        relay_loop: asyncio.AbstractEventLoop | None = None
        relay_cleanup_release: asyncio.Event | None = None
        registry = TaskRegistry()

        async def _tracked_handler(payload: TaskPayload) -> str:
            nonlocal job1_cancelled, job1_loop, job1_release
            assert isinstance(payload, _PlainPlatformPayloadV1)
            executed_notes.append(payload.note)
            if payload.note == "job-1":
                job1_loop = asyncio.get_running_loop()
                job1_release = asyncio.Event()
                job1_started.set()
                try:
                    await job1_release.wait()
                except asyncio.CancelledError:
                    job1_cancelled = True
                    raise
            return "ok"

        tracked_task = registry.register(
            name="s2t6.sigterm_stop_claim",
            payload_models={1: _PlainPlatformPayloadV1},
            retry_policy=NO_RETRY,
            handler=_tracked_handler,
        )

        async def _enqueue_job(note: str) -> int:
            engine = create_platform_engine(plat_url)
            factory = create_platform_session_factory(engine)
            try:
                async with factory() as p_sess:
                    res = await defer_platform_task(
                        p_sess,
                        tracked_task,
                        _PlainPlatformPayloadV1(note=note),
                        tenant_id=None,
                        business_op_id=uuid4(),
                        meta=_TEST_TASK_META,
                    )
                    await p_sess.commit()
                    assert res.procrastinate_job_id is not None
                    return res.procrastinate_job_id
            finally:
                await engine.dispose()

        job1_id = _run_async(_enqueue_job("job-1"))
        job2_holder: list[int] = []

        async def _slow_cleanup_relay(
            *_args: object,
            stop_event: asyncio.Event | None = None,
            **_kwargs: object,
        ) -> None:
            nonlocal relay_loop, relay_cleanup_release
            relay_loop = asyncio.get_running_loop()
            relay_cleanup_release = asyncio.Event()
            try:
                if stop_event is not None:
                    await stop_event.wait()
                else:
                    await asyncio.Event().wait()
            finally:
                relay_cleanup_started.set()
                # 模拟 relay 取消清理阶段暂挂（如归还租户连接/回滚事务），不受重复 cancel 打断
                while not relay_cleanup_release.is_set():
                    try:
                        await relay_cleanup_release.wait()
                    except asyncio.CancelledError:
                        continue

        thread_errors: list[BaseException] = []

        def _drive_sigterm_and_enqueue_job2() -> None:
            try:
                if not job1_started.wait(timeout=8.0):
                    raise TimeoutError("等待 1 号在途作业启动超时")
                os.kill(os.getpid(), signal.SIGTERM)
                if not relay_cleanup_started.wait(timeout=5.0):
                    raise TimeoutError("等待 relay 进入清理阶段超时")

                # 在 relay 尚未结束清理期间向平台队列投递 2 号新作业（此时 concurrency=2 有空闲槽位）
                job2_id = _run_async(_enqueue_job("job-2"))
                job2_holder.append(job2_id)

                # 等待短窗，验证 worker 不会领取 2 号作业
                time.sleep(0.5)
                assert "job-2" not in executed_notes

                assert relay_loop is not None
                assert relay_cleanup_release is not None
                assert job1_loop is not None
                assert job1_release is not None
                relay_loop.call_soon_threadsafe(relay_cleanup_release.set)
                job1_loop.call_soon_threadsafe(job1_release.set)
            except BaseException as exc:
                thread_errors.append(exc)
                if relay_loop is not None and relay_cleanup_release is not None:
                    relay_loop.call_soon_threadsafe(relay_cleanup_release.set)
                if job1_loop is not None and job1_release is not None:
                    job1_loop.call_soon_threadsafe(job1_release.set)

        driver_thread = threading.Thread(target=_drive_sigterm_and_enqueue_job2, daemon=True)
        driver_thread.start()

        async def _run_with_two_slots(_settings: Settings) -> None:
            await asyncio.wait_for(
                run_worker_async(
                    _settings,
                    registry=registry,
                    concurrency=2,
                    fault_shutdown_timeout=0.2,
                    install_signal_handlers=True,
                ),
                timeout=10.0,
            )

        with monkeypatch.context() as patch_ctx:
            patch_ctx.setenv("PLATFORM_DATABASE_URL", plat_url)
            patch_ctx.setenv("TOKEN_SIGNING_KEY", secrets.token_hex(32))
            patch_ctx.setenv("CONFIG_ENCRYPTION_KEY", generate_encryption_key())
            patch_ctx.setenv("APP_ENV", "test")
            patch_ctx.setattr(worker_module, "run_outbox_relay_loop", _slow_cleanup_relay)
            patch_ctx.setattr(worker_module, "run_worker_async", _run_with_two_slots)
            exit_code = worker_module.main([])

        driver_thread.join(timeout=5.0)
        assert thread_errors == []
        assert exit_code == 0
        assert job1_cancelled is False
        assert executed_notes == ["job-1"]
        assert len(job2_holder) == 1
        job2_id = job2_holder[0]

        async def _assert_final_db_state() -> None:
            engine = create_platform_engine(plat_url)
            factory = create_platform_session_factory(engine)
            try:
                async with factory() as p_sess:
                    rows = {
                        row["id"]: (row["status"], row["attempts"])
                        for row in (
                            await p_sess.execute(
                                text("SELECT id, status::text AS status, attempts FROM procrastinate_jobs")
                            )
                        ).mappings()
                    }
                    assert rows[job1_id] == ("succeeded", 1)
                    assert rows[job2_id] == ("todo", 0)
                    worker_count = await p_sess.scalar(text("SELECT COUNT(*) FROM procrastinate_workers"))
                    assert worker_count == 0
            finally:
                await engine.dispose()

        _run_async(_assert_final_db_state())

    _assert_databases_removed(platform_admin_url, (plat_db,))


def test_tenant_task_structured_logs_distinguish_all_four_failure_reasons_by_job_id_without_leaking_payload(
    platform_admin_url: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """【高危回归】4 类租户任务失败在结构化日志中可按 job_id 精准区分白名单中文原因且零载荷泄露。"""
    tenant_head = get_tenant_schema_head()
    code_maint = _random_tenant_code("log_mnt")
    code_dis = _random_tenant_code("log_dis")
    code_exp = _random_tenant_code("log_exp")
    code_prov = _random_tenant_code("log_prv")
    id_maint = uuid4()
    id_dis = uuid4()
    id_exp = uuid4()
    id_prov = uuid4()
    id_missing = uuid4()
    formatter = JsonLogFormatter()

    sentinels = (
        "PAYLOAD_SENTINEL_MAINT_1101",
        "PAYLOAD_SENTINEL_DIS_2202",
        "PAYLOAD_SENTINEL_EXP_3303",
        "PAYLOAD_SENTINEL_MISS_4404",
        "PAYLOAD_SENTINEL_PROV_5505",
    )

    with temporary_platform_database(platform_admin_url) as (plat_db, plat_url):

        async def _scenario() -> None:
            platform_engine = create_platform_engine(plat_url)
            platform_factory = create_platform_session_factory(platform_engine)
            pool = TenantEnginePool()
            registry = TaskRegistry()

            async def _tenant_handler(payload: TaskPayload) -> str:
                assert isinstance(payload, _TenantNotePayloadV1)

                async def _body(t_session: AsyncSession) -> str:
                    _ = t_session
                    return "ok"

                return await run_tenant_task_context(payload.tenant_id, _body)

            task = registry.register(
                name="s2t6.failure_reason_logs",
                payload_models={1: _TenantNotePayloadV1},
                retry_policy=TaskRetryPolicy(max_retries=2, wait_seconds=0),
                handler=_tenant_handler,
            )

            try:
                async with platform_factory() as p_sess:
                    await _seed_tenant_row(
                        p_sess,
                        tenant_id=id_maint,
                        code=code_maint,
                        lifecycle_status=TenantLifecycleStatus.MAINTENANCE,
                        schema_revision=tenant_head,
                    )
                    await _seed_tenant_row(
                        p_sess,
                        tenant_id=id_dis,
                        code=code_dis,
                        lifecycle_status=TenantLifecycleStatus.DISABLED,
                        schema_revision=tenant_head,
                    )
                    await _seed_tenant_row(
                        p_sess,
                        tenant_id=id_exp,
                        code=code_exp,
                        lifecycle_status=TenantLifecycleStatus.READY,
                        schema_revision=tenant_head,
                        expires_at=datetime.now(UTC) - timedelta(minutes=5),
                    )
                    await _seed_tenant_row(
                        p_sess,
                        tenant_id=id_prov,
                        code=code_prov,
                        lifecycle_status=TenantLifecycleStatus.PROVISIONING,
                        schema_revision=None,
                    )

                    j_maint = await defer_platform_task(
                        p_sess,
                        task,
                        _TenantNotePayloadV1(tenant_id=id_maint, note=sentinels[0]),
                        tenant_id=id_maint,
                        business_op_id=uuid4(),
                        meta=_TEST_TASK_META,
                    )
                    j_dis = await defer_platform_task(
                        p_sess,
                        task,
                        _TenantNotePayloadV1(tenant_id=id_dis, note=sentinels[1]),
                        tenant_id=id_dis,
                        business_op_id=uuid4(),
                        meta=_TEST_TASK_META,
                    )
                    j_exp = await defer_platform_task(
                        p_sess,
                        task,
                        _TenantNotePayloadV1(tenant_id=id_exp, note=sentinels[2]),
                        tenant_id=id_exp,
                        business_op_id=uuid4(),
                        meta=_TEST_TASK_META,
                    )
                    j_miss = await defer_platform_task(
                        p_sess,
                        task,
                        _TenantNotePayloadV1(tenant_id=id_missing, note=sentinels[3]),
                        tenant_id=id_missing,
                        business_op_id=uuid4(),
                        meta=_TEST_TASK_META,
                    )
                    j_prov = await defer_platform_task(
                        p_sess,
                        task,
                        _TenantNotePayloadV1(tenant_id=id_prov, note=sentinels[4]),
                        tenant_id=id_prov,
                        business_op_id=uuid4(),
                        meta=_TEST_TASK_META,
                    )
                    await p_sess.commit()

                assert j_maint.procrastinate_job_id is not None
                assert j_dis.procrastinate_job_id is not None
                assert j_exp.procrastinate_job_id is not None
                assert j_miss.procrastinate_job_id is not None
                assert j_prov.procrastinate_job_id is not None

                proc_app = create_procrastinate_app(plat_url, registry=registry)
                runtime_ctx = TaskRuntimeContext(platform_session_factory=platform_factory, engine_pool=pool)

                caplog.clear()
                with (
                    caplog.at_level(logging.WARNING, logger="app.tasks.app"),
                    bind_task_runtime(runtime_ctx),
                ):
                    async with proc_app.open_async():
                        for _ in range(4):
                            await proc_app.run_worker_async(
                                queues=["default"],
                                wait=False,
                                listen_notify=False,
                                install_signal_handlers=False,
                            )

                # 1. 校验数据库终态与尝试次数
                async with platform_factory() as p_sess:
                    states = {
                        row["id"]: (row["status"], row["attempts"])
                        for row in (
                            await p_sess.execute(
                                text("SELECT id, status::text AS status, attempts FROM procrastinate_jobs")
                            )
                        ).mappings()
                    }
                assert states[j_maint.procrastinate_job_id] == ("failed", 3)
                assert states[j_dis.procrastinate_job_id] == ("failed", 1)
                assert states[j_exp.procrastinate_job_id] == ("failed", 1)
                assert states[j_miss.procrastinate_job_id] == ("failed", 1)
                assert states[j_prov.procrastinate_job_id] == ("failed", 1)

                # 2. 按 job_id 校验结构化 JSON 日志中的具体白名单中文 failure_reason
                formatted_logs = [json.loads(formatter.format(rec)) for rec in caplog.records]
                failed_by_job = {
                    rec["job_id"]: rec for rec in formatted_logs if rec.get("status") == "failed" and "job_id" in rec
                }

                assert (
                    failed_by_job[j_maint.procrastinate_job_id]["failure_reason"]
                    == TenantTaskFailureReason.MAINTENANCE_RETRIES_EXHAUSTED.value
                )
                assert (
                    failed_by_job[j_dis.procrastinate_job_id]["failure_reason"]
                    == TenantTaskFailureReason.TENANT_DISABLED.value
                )
                assert (
                    failed_by_job[j_exp.procrastinate_job_id]["failure_reason"]
                    == TenantTaskFailureReason.TENANT_EXPIRED.value
                )
                assert (
                    failed_by_job[j_miss.procrastinate_job_id]["failure_reason"]
                    == TenantTaskFailureReason.TENANT_NOT_FOUND.value
                )
                assert (
                    failed_by_job[j_prov.procrastinate_job_id]["failure_reason"]
                    == TenantTaskFailureReason.TENANT_NOT_READY.value
                )

                # 维护中前 2 次重试日志同样带有受控中文原因
                retrying_maint = [
                    rec
                    for rec in formatted_logs
                    if rec.get("job_id") == j_maint.procrastinate_job_id and rec.get("status") == "retrying"
                ]
                assert len(retrying_maint) == 2
                assert all(
                    rec.get("failure_reason") == TenantTaskFailureReason.MAINTENANCE_RETRYING.value
                    for rec in retrying_maint
                )

                # 3. 确认全部结构化日志零载荷哨兵与连接串泄露
                serialized = json.dumps(formatted_logs, ensure_ascii=False)
                for sentinel in sentinels:
                    assert sentinel not in serialized
                assert plat_url not in serialized
                assert "postgresql" not in serialized.lower()
            finally:
                await pool.dispose_all()
                await platform_engine.dispose()

        _run_async(_scenario())

    _assert_databases_removed(platform_admin_url, (plat_db,))
