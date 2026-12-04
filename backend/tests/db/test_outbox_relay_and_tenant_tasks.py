"""S2-T6 发件箱转交循环、租户任务执行辅助与 worker 启动合流真实 PostgreSQL 18 集成测试。"""

import asyncio
import json
import logging
import os
import secrets
import subprocess
import sys
from collections.abc import Coroutine, Generator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from pydantic import SecretStr
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.pool import NullPool

from app.core.errors import ErrorCode
from app.core.logging import JsonLogFormatter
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
from app.tasks.dispatch import DispatchStatus, defer_platform_task, enqueue_tenant_task
from app.tasks.outbox_relay import (
    mark_outbox_row_relayed,
    relay_all_ready_tenants_once,
    relay_tenant_outbox,
)
from app.tasks.registry import NO_RETRY, TaskPayload, TaskRegistry, TaskRetryPolicy
from app.tasks.tenant_context import (
    TaskRuntimeContext,
    TenantTaskMaintenanceError,
    TenantTaskPayload,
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
from tests.conftest import ALEMBIC_INI, BACKEND_DIR, temporary_platform_database

_PREVIOUS_PLATFORM_REVISION = "b576e8202ba1"


class _TenantNotePayloadV1(TenantTaskPayload):
    payload_version: Literal[1] = 1
    note: str


def _run_async[T](coro: Coroutine[object, object, T]) -> T:
    return asyncio.run(coro)


def _random_tenant_code(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex[:8]}"


def _set_database_comment(raw_admin_url: str, db_name: str, comment: str | None) -> None:
    admin_engine = create_engine(make_url(raw_admin_url), isolation_level="AUTOCOMMIT", poolclass=NullPool)
    try:
        with admin_engine.connect() as conn:
            if comment is None:
                conn.execute(text(f'COMMENT ON DATABASE "{db_name}" IS NULL'))
            else:
                escaped = comment.replace("'", "''")
                conn.execute(text(f"COMMENT ON DATABASE \"{db_name}\" IS '{escaped}'"))
    finally:
        admin_engine.dispose()


@contextmanager
def _managed_tenant_database(
    raw_admin_url: str,
    *,
    tenant_code: str,
    comment: str | None = None,
) -> Generator[str]:
    """创建带身份标记并迁移至 head 的临时租户库，退出时强制删除，保证零残留。"""
    admin_url = make_url(raw_admin_url)
    db_name = tenant_database_name(tenant_code)
    admin_engine = create_engine(admin_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
    created = False
    try:
        with admin_engine.connect() as admin_conn:
            admin_conn.execute(text(f'CREATE DATABASE "{db_name}"'))
            created = True
            if comment is not None:
                escaped = comment.replace("'", "''")
                admin_conn.execute(text(f"COMMENT ON DATABASE \"{db_name}\" IS '{escaped}'"))

        target_engine = create_engine(admin_url.set(database=db_name), poolclass=NullPool)
        try:
            with target_engine.connect() as target_conn:
                cfg = Config(str(ALEMBIC_INI), ini_section="tenant")
                cfg.attributes["connection"] = target_conn
                command.upgrade(cfg, "head")
        finally:
            target_engine.dispose()

        yield db_name
    finally:
        if created:
            with admin_engine.connect() as admin_conn:
                admin_conn.execute(text(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)'))
        admin_engine.dispose()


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
                    )
                    await enqueue_tenant_task(
                        t_sess,
                        note_task,
                        _TenantNotePayloadV1(tenant_id=id_a, note="崩溃后补标记并执行"),
                        business_op_id=op_crash,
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
                        )
                    await t_sess.commit()

                    # 同一 business_op_id 重复写入租户发件箱被唯一键拒绝
                    with pytest.raises(IntegrityError):
                        await enqueue_tenant_task(
                            t_sess,
                            task,
                            _TenantNotePayloadV1(tenant_id=id_a, note="重复业务操作"),
                            business_op_id=op_ids[0],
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
                            sess_a, task, _TenantNotePayloadV1(tenant_id=id_a, note="租户A"), business_op_id=op_a
                        )
                        await sess_a.commit()
                    async with open_tenant_session(id_b, platform_session=p_sess, engine_pool=pool) as sess_b:
                        await enqueue_tenant_task(
                            sess_b, task, _TenantNotePayloadV1(tenant_id=id_b, note="租户B"), business_op_id=op_b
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
                    )
                    j_disabled = await defer_platform_task(
                        p_sess,
                        tenant_task,
                        _TenantNotePayloadV1(tenant_id=id_b, note="停用租户立即失败"),
                        tenant_id=id_b,
                        business_op_id=uuid4(),
                    )
                    j_missing = await defer_platform_task(
                        p_sess,
                        tenant_task,
                        _TenantNotePayloadV1(tenant_id=missing_id, note="不存在租户立即失败"),
                        tenant_id=missing_id,
                        business_op_id=uuid4(),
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
            app_env=AppEnv.TEST,
        )
        secret_exc_sentinel = "SECRET_SUBSYSTEM_ERR_SENTINEL_5129"

        # 2a. 发件箱转交循环异常 -> 取消 Procrastinate worker，抛 WorkerSubsystemError
        async def _verify_relay_failure_cancels_worker() -> None:
            worker_cancelled = False

            async def _fake_worker(_proc_app: object, *, concurrency: int) -> None:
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

            async def _boom_worker(_proc_app: object, *, concurrency: int) -> None:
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
        async def _early_exit_worker(_proc_app: object, *, concurrency: int) -> None:
            _ = concurrency
            await asyncio.sleep(0.02)

        async def _waiting_relay(*_args: object, **_kwargs: object) -> None:
            await asyncio.Event().wait()

        with monkeypatch.context() as patch_ctx:
            patch_ctx.setenv("PLATFORM_DATABASE_URL", plat_url)
            patch_ctx.setenv("TOKEN_SIGNING_KEY", secrets.token_hex(32))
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
                app_env=AppEnv.TEST,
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
