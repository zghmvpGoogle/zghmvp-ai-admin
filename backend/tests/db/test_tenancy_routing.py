"""S2-T4 真实 PostgreSQL 18 租户连接路由、物理隔离、库身份标记、并发建池与启动版本核对测试。"""

import asyncio
import json
import logging
import secrets
import threading
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Generator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import cast
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from fastapi import Header, Request
from fastapi.responses import Response
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.pool import NullPool

from app.auth.guard import TenantContext, get_tenant_context
from app.core.deps import TenantReadSession, TenantWriteSession, get_platform_session
from app.core.errors import AppError, ErrorCode, ErrorResponse
from app.core.logging import JsonLogFormatter
from app.core.settings import AppEnv, Settings
from app.db.platform.accounts import PlatformAccount
from app.db.platform.plans import Plan
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.platform.tenants import Tenant, TenantLifecycleStatus, TenantMigrationStatus
from app.db.tenant.meta import TenantMeta
from app.main import create_app
from app.tenancy import (
    PlatformSchemaVersionError,
    TenantEnginePool,
    create_tenant_engine,
    dispose_all_tenant_engines,
    dispose_tenant_engine,
    get_platform_schema_head,
    get_tenant_schema_head,
    open_tenant_provisioning_session,
    open_tenant_session,
    tenant_database_name,
    tenant_identity_marker,
    verify_platform_schema_head,
)
from tests.conftest import ALEMBIC_INI, temporary_platform_database

_PREVIOUS_PLATFORM_REVISION = "b576e8202ba1"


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
    migrate: bool = True,
) -> Generator[str]:
    """在真实 PostgreSQL 18 上创建带随机编码的临时租户库，可选写入注释与迁移，结束时强制清理。"""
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

        if migrate:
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


async def _seed_tenant_row(
    session: AsyncSession,
    *,
    tenant_id: UUID | None = None,
    code: str,
    lifecycle_status: TenantLifecycleStatus = TenantLifecycleStatus.READY,
    schema_revision: str | None = None,
    expires_at: datetime | None = None,
) -> Tenant:
    suffix = uuid4().hex[:8]
    initiator = PlatformAccount(
        username=f"init_{suffix}",
        display_name=f"发起人_{suffix}",
        email=f"init_{suffix}@example.com",
        password_hash="$argon2id$v=19$m=65536,t=3,p=4$dummy$hash",
    )
    plan = Plan(code=f"plan_{suffix}", name=f"测试套餐_{suffix}")
    session.add_all([initiator, plan])
    await session.flush()

    tenant = Tenant(
        id=tenant_id if tenant_id is not None else uuid4(),
        code=code,
        name=f"测试租户_{code}",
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


def test_dual_tenant_routing_enforces_physical_isolation_and_cleans_up(
    platform_admin_url: str,
    platform_db_url: str,
) -> None:
    tenant_head = get_tenant_schema_head()
    code_a = _random_tenant_code("iso_a")
    code_b = _random_tenant_code("iso_b")
    id_a = uuid4()
    id_b = uuid4()

    with (
        _managed_tenant_database(platform_admin_url, tenant_code=code_a, comment=tenant_identity_marker(id_a)) as db_a,
        _managed_tenant_database(platform_admin_url, tenant_code=code_b, comment=tenant_identity_marker(id_b)) as db_b,
    ):

        async def _scenario() -> None:
            platform_engine = create_platform_engine(platform_db_url)
            platform_factory = create_platform_session_factory(platform_engine)
            try:
                async with platform_factory() as p_sess:
                    await _seed_tenant_row(p_sess, tenant_id=id_a, code=code_a, schema_revision=tenant_head)
                    await _seed_tenant_row(p_sess, tenant_id=id_b, code=code_b, schema_revision=tenant_head)

                # 分别写入各租户独有的元数据行
                async with platform_factory() as p_sess:
                    async with open_tenant_session(id_a, platform_session=p_sess) as sess_a:
                        assert (await sess_a.execute(text("SELECT current_database()"))).scalar_one() == db_a
                        sess_a.add(TenantMeta(id=1, tenant_id=id_a, tenant_code=code_a))
                        await sess_a.commit()

                    async with open_tenant_session(id_b, platform_session=p_sess) as sess_b:
                        assert (await sess_b.execute(text("SELECT current_database()"))).scalar_one() == db_b
                        sess_b.add(TenantMeta(id=1, tenant_id=id_b, tenant_code=code_b))
                        await sess_b.commit()

                # 经 A 的会话只能读到 A 库与 A 数据；经 B 的会话只能读到 B 库与 B 数据
                async with platform_factory() as p_sess:
                    async with open_tenant_session(id_a, platform_session=p_sess) as sess_a:
                        assert (await sess_a.execute(text("SELECT current_database()"))).scalar_one() == db_a
                        rows_a = (await sess_a.execute(select(TenantMeta))).scalars().all()
                        assert len(rows_a) == 1
                        assert rows_a[0].tenant_id == id_a
                        assert rows_a[0].tenant_code == code_a

                    async with open_tenant_session(id_b, platform_session=p_sess) as sess_b:
                        assert (await sess_b.execute(text("SELECT current_database()"))).scalar_one() == db_b
                        rows_b = (await sess_b.execute(select(TenantMeta))).scalars().all()
                        assert len(rows_b) == 1
                        assert rows_b[0].tenant_id == id_b
                        assert rows_b[0].tenant_code == code_b
            finally:
                await dispose_all_tenant_engines()
                await platform_engine.dispose()

        _run_async(_scenario())

    # 确认两个临时租户库已彻底删除无残留
    admin_engine = create_engine(platform_admin_url, poolclass=NullPool)
    try:
        with admin_engine.connect() as conn:
            remaining = conn.execute(
                text("SELECT datname FROM pg_database WHERE datname IN (:a, :b)"),
                {"a": db_a, "b": db_b},
            ).all()
            assert remaining == []
    finally:
        admin_engine.dispose()


def test_identity_marker_mismatch_missing_or_forged_blocks_pool_and_json_logs_safe_fields(
    platform_admin_url: str,
    platform_db_url: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    tenant_head = get_tenant_schema_head()
    id_missing_db = uuid4()
    id_no_comment = uuid4()
    id_forged = uuid4()
    id_wrong_uuid = uuid4()
    other_uuid = uuid4()
    forged_comment = "FORGED_COMMENT_SENTINEL_7731"
    code_missing_db = _random_tenant_code("nodb")
    code_no_comment = _random_tenant_code("nocom")
    code_forged = _random_tenant_code("forge")
    code_wrong_uuid = _random_tenant_code("wrong")
    formatter = JsonLogFormatter()
    parsed_url = make_url(platform_db_url)

    with (
        _managed_tenant_database(platform_admin_url, tenant_code=code_no_comment, comment=None, migrate=False),
        _managed_tenant_database(platform_admin_url, tenant_code=code_forged, comment=forged_comment, migrate=False),
        _managed_tenant_database(
            platform_admin_url,
            tenant_code=code_wrong_uuid,
            comment=tenant_identity_marker(other_uuid),
            migrate=False,
        ),
    ):

        async def _scenario() -> None:
            created_engines = 0

            def _counting_factory(url: URL, pool_size: int, max_overflow: int) -> AsyncEngine:
                nonlocal created_engines
                created_engines += 1
                return create_tenant_engine(url, pool_size, max_overflow)

            pool = TenantEnginePool(engine_factory=_counting_factory)
            platform_engine = create_platform_engine(platform_db_url)
            platform_factory = create_platform_session_factory(platform_engine)
            try:
                async with platform_factory() as p_sess:
                    for tid, code in (
                        (id_missing_db, code_missing_db),
                        (id_no_comment, code_no_comment),
                        (id_forged, code_forged),
                        (id_wrong_uuid, code_wrong_uuid),
                    ):
                        await _seed_tenant_row(p_sess, tenant_id=tid, code=code, schema_revision=tenant_head)

                expected_cases = (
                    (id_missing_db, code_missing_db, False),
                    (id_no_comment, code_no_comment, False),
                    (id_forged, code_forged, True),
                    (id_wrong_uuid, code_wrong_uuid, True),
                )
                with caplog.at_level(logging.ERROR):
                    for tid, code, expected_marker_present in expected_cases:
                        start_idx = len(caplog.records)
                        async with platform_factory() as p_sess:
                            with pytest.raises(AppError) as exc_info:
                                async with open_tenant_session(tid, platform_session=p_sess, engine_pool=pool):
                                    pass
                            assert exc_info.value.code is ErrorCode.INTERNAL_ERROR
                            assert exc_info.value.status_code == 500
                            assert pool.get_engine(tid) is None

                        db_name = tenant_database_name(code)
                        new_records = caplog.records[start_idx:]
                        formatted_payloads = [json.loads(formatter.format(rec)) for rec in new_records]
                        assert any(
                            payload.get("tenant_id") == str(tid)
                            and payload.get("database_name") == db_name
                            and payload.get("marker_present") is expected_marker_present
                            for payload in formatted_payloads
                        ), f"JsonLogFormatter 缺失安全诊断字段：{formatted_payloads}"

                assert created_engines == 0
                assert pool.active_tenant_ids() == ()
                for rec in caplog.records:
                    rendered_json = formatter.format(rec)
                    assert "postgresql+psycopg://" not in rendered_json
                    assert platform_db_url not in rendered_json
                    assert forged_comment not in rendered_json
                    assert str(other_uuid) not in rendered_json
                    if parsed_url.password:
                        assert parsed_url.password not in rendered_json
            finally:
                await pool.dispose_all()
                await platform_engine.dispose()

        _run_async(_scenario())


def test_concurrent_first_access_creates_single_engine_and_dispose_drains_and_recovers(
    platform_admin_url: str,
    platform_db_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant_head = get_tenant_schema_head()
    code = _random_tenant_code("conc")
    tid = uuid4()

    with _managed_tenant_database(platform_admin_url, tenant_code=code, comment=tenant_identity_marker(tid)) as db_name:

        async def _scenario() -> None:
            created_engines: list[tuple[AsyncEngine, int, int]] = []

            def _recording_factory(url: URL, pool_size: int, max_overflow: int) -> AsyncEngine:
                engine = create_tenant_engine(url, pool_size, max_overflow)
                created_engines.append((engine, pool_size, max_overflow))
                return engine

            pool = TenantEnginePool(engine_factory=_recording_factory)
            platform_engine = create_platform_engine(platform_db_url)
            platform_factory = create_platform_session_factory(platform_engine)
            try:
                async with platform_factory() as p_sess:
                    await _seed_tenant_row(p_sess, tenant_id=tid, code=code, schema_revision=tenant_head)

                async def _worker() -> str:
                    async with (
                        platform_factory() as p_sess,
                        open_tenant_session(tid, platform_session=p_sess, engine_pool=pool) as t_sess,
                    ):
                        return str((await t_sess.execute(text("SELECT current_database()"))).scalar_one())

                # 1. 10 并发首次访问同一租户只建 1 个引擎
                results = await asyncio.gather(*(_worker() for _ in range(10)))
                assert results == [db_name] * 10
                assert len(created_engines) == 1
                first_engine, pool_size, max_overflow = created_engines[0]
                assert pool_size == 3
                assert max_overflow == 2
                assert first_engine.sync_engine.hide_parameters is True
                assert pool.get_engine(tid) is first_engine

                # 2. 懒会话已借出但尚未发出首条 SQL 时触发 dispose：dispose 必须等待归还且阻断新借用；
                # 退出上下文并 dispose 后，保留的旧懒会话引用必须彻底关闭且不触发任何连接 checkout
                borrowed = asyncio.Event()
                release_lazy = asyncio.Event()
                captured_lazy_session: AsyncSession | None = None

                async def _lazy_holder() -> None:
                    nonlocal captured_lazy_session
                    async with (
                        platform_factory() as p_sess,
                        open_tenant_session(tid, platform_session=p_sess, engine_pool=pool) as lazy_sess,
                    ):
                        captured_lazy_session = lazy_sess
                        borrowed.set()
                        await release_lazy.wait()

                holder_task = asyncio.create_task(_lazy_holder())
                await borrowed.wait()

                dispose_task = asyncio.create_task(dispose_tenant_engine(tid, engine_pool=pool))
                second_dispose_task = asyncio.create_task(dispose_tenant_engine(tid, engine_pool=pool))
                await asyncio.sleep(0.05)
                assert not dispose_task.done(), "在途懒会话未归还前 dispose 不得提前返回"

                waiting_borrow = asyncio.create_task(_worker())
                await asyncio.sleep(0.05)
                assert not waiting_borrow.done(), "dispose 排空期间新会话不得抢占旧引擎"

                release_lazy.set()
                await holder_task
                dispose_results = await asyncio.gather(dispose_task, second_dispose_task)
                assert sorted(dispose_results) == [False, True]

                checkouts_after_dispose = 0

                def _count_checkout(*_args: object) -> None:
                    nonlocal checkouts_after_dispose
                    checkouts_after_dispose += 1

                event.listen(first_engine.sync_engine, "checkout", _count_checkout)
                try:
                    assert captured_lazy_session is not None
                    with pytest.raises(InvalidRequestError, match="permanently closed"):
                        await captured_lazy_session.execute(text("SELECT 1"))
                    assert checkouts_after_dispose == 0
                finally:
                    event.remove(first_engine.sync_engine, "checkout", _count_checkout)

                assert await waiting_borrow == db_name
                assert len(created_engines) == 2

                # 3. dispose 抛异常时不丢失条目，故障恢复后重试成功并清理空锁槽位
                second_engine = created_engines[1][0]
                real_dispose = AsyncEngine.dispose
                fail_once = True

                async def _flaky_dispose(self: AsyncEngine, close: bool = True) -> None:
                    nonlocal fail_once
                    if self is second_engine and fail_once:
                        fail_once = False
                        raise RuntimeError("模拟引擎释放失败")
                    await real_dispose(self, close=close)

                monkeypatch.setattr(AsyncEngine, "dispose", _flaky_dispose)
                with pytest.raises(RuntimeError, match="模拟引擎释放失败"):
                    await dispose_tenant_engine(tid, engine_pool=pool)
                assert pool.get_engine(tid) is second_engine

                assert await dispose_tenant_engine(tid, engine_pool=pool) is True
                assert await dispose_tenant_engine(tid, engine_pool=pool) is False
                assert pool.get_engine(tid) is None
                loop_state = pool._existing_state_for_current_loop()
                assert loop_state is not None
                assert tid not in loop_state.locks
            finally:
                await pool.dispose_all()
                await platform_engine.dispose()

        _run_async(_scenario())


def test_event_loop_isolation_and_tampered_comment_evicts_cached_engine(
    platform_admin_url: str,
    platform_db_url: str,
) -> None:
    tenant_head = get_tenant_schema_head()
    code = _random_tenant_code("loop")
    tid = uuid4()

    with _managed_tenant_database(platform_admin_url, tenant_code=code, comment=tenant_identity_marker(tid)) as db_name:

        async def _seed() -> None:
            platform_engine = create_platform_engine(platform_db_url)
            platform_factory = create_platform_session_factory(platform_engine)
            try:
                async with platform_factory() as p_sess:
                    await _seed_tenant_row(p_sess, tenant_id=tid, code=code, schema_revision=tenant_head)
            finally:
                await platform_engine.dispose()

        _run_async(_seed())

        # 1. 两个并发事件循环各自建池；循环 1 关闭所有租户引擎不影响循环 2
        shared_pool = TenantEnginePool()
        both_created = threading.Barrier(2)
        loop1_disposed = threading.Event()
        loop_engines: dict[str, AsyncEngine] = {}
        loop_errors: list[BaseException] = []

        def _run_loop(label: str, *, dispose_first: bool) -> None:
            async def _body() -> None:
                platform_engine = create_platform_engine(platform_db_url)
                platform_factory = create_platform_session_factory(platform_engine)
                try:
                    async with (
                        platform_factory() as p_sess,
                        open_tenant_session(tid, platform_session=p_sess, engine_pool=shared_pool) as t_sess,
                    ):
                        assert (await t_sess.execute(text("SELECT current_database()"))).scalar_one() == db_name
                    eng = shared_pool.get_engine(tid)
                    assert eng is not None
                    loop_engines[label] = eng

                    await asyncio.to_thread(both_created.wait, 10.0)
                    if dispose_first:
                        await shared_pool.dispose_all()
                        assert shared_pool.get_engine(tid) is None
                        loop1_disposed.set()
                    else:
                        await asyncio.to_thread(loop1_disposed.wait, 10.0)
                        assert shared_pool.get_engine(tid) is eng
                        async with (
                            platform_factory() as p_sess,
                            open_tenant_session(tid, platform_session=p_sess, engine_pool=shared_pool) as t_sess,
                        ):
                            assert (await t_sess.execute(text("SELECT current_database()"))).scalar_one() == db_name
                        await shared_pool.dispose_all()
                finally:
                    await platform_engine.dispose()

            try:
                asyncio.run(_body())
            except BaseException as exc:
                loop_errors.append(exc)

        t1 = threading.Thread(target=_run_loop, args=("loop1",), kwargs={"dispose_first": True})
        t2 = threading.Thread(target=_run_loop, args=("loop2",), kwargs={"dispose_first": False})
        t1.start()
        t2.start()
        t1.join(timeout=15.0)
        t2.join(timeout=15.0)
        assert loop_errors == []
        assert loop_engines["loop1"] is not loop_engines["loop2"]

        # 2. 连续两次 asyncio.run 不复用已关闭循环的引擎（即便第一次未主动 dispose）
        seq_pool = TenantEnginePool()

        async def _touch_without_dispose() -> AsyncEngine:
            platform_engine = create_platform_engine(platform_db_url)
            platform_factory = create_platform_session_factory(platform_engine)
            try:
                async with (
                    platform_factory() as p_sess,
                    open_tenant_session(tid, platform_session=p_sess, engine_pool=seq_pool) as t_sess,
                ):
                    assert (await t_sess.execute(text("SELECT current_database()"))).scalar_one() == db_name
                eng = seq_pool.get_engine(tid)
                assert eng is not None
                return eng
            finally:
                await platform_engine.dispose()

        first_loop_engine = _run_async(_touch_without_dispose())

        async def _second_loop_and_tamper_eviction() -> None:
            platform_engine = create_platform_engine(platform_db_url)
            platform_factory = create_platform_session_factory(platform_engine)
            try:
                async with (
                    platform_factory() as p_sess,
                    open_tenant_session(tid, platform_session=p_sess, engine_pool=seq_pool) as t_sess,
                ):
                    assert (await t_sess.execute(text("SELECT current_database()"))).scalar_one() == db_name
                second_loop_engine = seq_pool.get_engine(tid)
                assert second_loop_engine is not None
                assert second_loop_engine is not first_loop_engine

                # 3. 篡改库身份注释后，provisioning 会话失败并驱逐缓存，紧随的业务会话亦被拒
                _set_database_comment(platform_admin_url, db_name, "tampered-marker")
                async with platform_factory() as p_sess:
                    with pytest.raises(AppError) as prov_exc:
                        async with open_tenant_provisioning_session(tid, platform_session=p_sess, engine_pool=seq_pool):
                            pass
                    assert prov_exc.value.code is ErrorCode.INTERNAL_ERROR
                    assert seq_pool.get_engine(tid) is None

                    with pytest.raises(AppError) as biz_exc:
                        async with open_tenant_session(tid, platform_session=p_sess, engine_pool=seq_pool):
                            pass
                    assert biz_exc.value.code is ErrorCode.INTERNAL_ERROR
                    assert seq_pool.get_engine(tid) is None
            finally:
                await seq_pool.dispose_all()
                await platform_engine.dispose()

        _run_async(_second_loop_and_tamper_eviction())


def test_provisioning_session_checks_identity_marker_only_not_lifecycle(
    platform_admin_url: str,
    platform_db_url: str,
) -> None:
    code_ok = _random_tenant_code("prov_ok")
    code_bad = _random_tenant_code("prov_bad")
    id_ok = uuid4()
    id_bad = uuid4()

    with (
        _managed_tenant_database(
            platform_admin_url, tenant_code=code_ok, comment=tenant_identity_marker(id_ok)
        ) as db_ok,
        _managed_tenant_database(
            platform_admin_url, tenant_code=code_bad, comment=tenant_identity_marker(uuid4()), migrate=False
        ),
    ):

        async def _scenario() -> None:
            platform_engine = create_platform_engine(platform_db_url)
            platform_factory = create_platform_session_factory(platform_engine)
            try:
                async with platform_factory() as p_sess:
                    # 开通中且尚未迁移版本：业务入口拒访，开通专用入口允许连接并写入元数据
                    await _seed_tenant_row(
                        p_sess,
                        tenant_id=id_ok,
                        code=code_ok,
                        lifecycle_status=TenantLifecycleStatus.PROVISIONING,
                        schema_revision=None,
                    )
                    await _seed_tenant_row(
                        p_sess,
                        tenant_id=id_bad,
                        code=code_bad,
                        lifecycle_status=TenantLifecycleStatus.PROVISIONING,
                        schema_revision=None,
                    )

                async with platform_factory() as p_sess:
                    with pytest.raises(AppError) as biz_exc:
                        async with open_tenant_session(id_ok, platform_session=p_sess):
                            pass
                    assert biz_exc.value.code is ErrorCode.TENANT_UNAVAILABLE
                    assert biz_exc.value.detail == {"reason": "not_ready"}

                    async with open_tenant_provisioning_session(id_ok, platform_session=p_sess) as prov_sess:
                        assert (await prov_sess.execute(text("SELECT current_database()"))).scalar_one() == db_ok
                        prov_sess.add(TenantMeta(id=1, tenant_id=id_ok, tenant_code=code_ok))
                        await prov_sess.commit()

                    # 开通专用入口依然严格校验库身份标记与租户存在性
                    with pytest.raises(AppError) as bad_marker_exc:
                        async with open_tenant_provisioning_session(id_bad, platform_session=p_sess):
                            pass
                    assert bad_marker_exc.value.code is ErrorCode.INTERNAL_ERROR

                    with pytest.raises(AppError) as missing_exc:
                        async with open_tenant_provisioning_session(uuid4(), platform_session=p_sess):
                            pass
                    assert missing_exc.value.code is ErrorCode.TENANT_UNAVAILABLE
                    assert missing_exc.value.detail == {"reason": "not_found"}
            finally:
                await dispose_all_tenant_engines()
                await platform_engine.dispose()

        _run_async(_scenario())


def test_fastapi_probe_route_returns_unified_error_bodies_and_derives_url_from_platform_session(
    platform_admin_url: str,
    platform_db_url: str,
    test_settings: Settings,
) -> None:
    tenant_head = get_tenant_schema_head()
    code_ready = _random_tenant_code("http_ok")
    code_bad_marker = _random_tenant_code("http_mk")
    id_ready = uuid4()
    id_bad_marker = uuid4()
    id_provisioning = uuid4()
    id_failed = uuid4()
    id_disabled = uuid4()
    id_maintenance = uuid4()
    id_rev_mismatch = uuid4()
    id_expired = uuid4()

    with (
        _managed_tenant_database(
            platform_admin_url, tenant_code=code_ready, comment=tenant_identity_marker(id_ready)
        ) as db_ready,
        _managed_tenant_database(
            platform_admin_url, tenant_code=code_bad_marker, comment="forged-marker", migrate=False
        ),
    ):

        async def _seed_all() -> None:
            platform_engine = create_platform_engine(platform_db_url)
            platform_factory = create_platform_session_factory(platform_engine)
            try:
                async with platform_factory() as p_sess:
                    now = datetime.now(UTC)
                    await _seed_tenant_row(
                        p_sess,
                        tenant_id=id_ready,
                        code=code_ready,
                        lifecycle_status=TenantLifecycleStatus.READY,
                        schema_revision=tenant_head,
                        expires_at=now + timedelta(days=7),
                    )
                    await _seed_tenant_row(
                        p_sess,
                        tenant_id=id_bad_marker,
                        code=code_bad_marker,
                        lifecycle_status=TenantLifecycleStatus.READY,
                        schema_revision=tenant_head,
                    )
                    await _seed_tenant_row(
                        p_sess,
                        tenant_id=id_provisioning,
                        code=_random_tenant_code("st_prov"),
                        lifecycle_status=TenantLifecycleStatus.PROVISIONING,
                        schema_revision=None,
                    )
                    await _seed_tenant_row(
                        p_sess,
                        tenant_id=id_failed,
                        code=_random_tenant_code("st_fail"),
                        lifecycle_status=TenantLifecycleStatus.FAILED,
                        schema_revision=None,
                    )
                    await _seed_tenant_row(
                        p_sess,
                        tenant_id=id_disabled,
                        code=_random_tenant_code("st_dis"),
                        lifecycle_status=TenantLifecycleStatus.DISABLED,
                        schema_revision=tenant_head,
                    )
                    await _seed_tenant_row(
                        p_sess,
                        tenant_id=id_maintenance,
                        code=_random_tenant_code("st_mnt"),
                        lifecycle_status=TenantLifecycleStatus.MAINTENANCE,
                        schema_revision=tenant_head,
                    )
                    await _seed_tenant_row(
                        p_sess,
                        tenant_id=id_rev_mismatch,
                        code=_random_tenant_code("st_rev"),
                        lifecycle_status=TenantLifecycleStatus.READY,
                        schema_revision="outdated_rev_001",
                    )
                    await _seed_tenant_row(
                        p_sess,
                        tenant_id=id_expired,
                        code=_random_tenant_code("st_exp"),
                        lifecycle_status=TenantLifecycleStatus.READY,
                        schema_revision=tenant_head,
                        expires_at=now - timedelta(minutes=1),
                    )
            finally:
                await platform_engine.dispose()

        _run_async(_seed_all())

        probe_app = create_app(settings=test_settings)

        def _probe_tenant_context(x_probe_tenant_id: str | None = Header(default=None)) -> TenantContext:
            if x_probe_tenant_id is None:
                raise AppError(ErrorCode.TENANT_SELECTION_REQUIRED, "请先选择租户")
            return TenantContext(
                tenant_id=UUID(x_probe_tenant_id),
                tenant_code="probe",
                tenant_name="Probe",
                account_id=uuid4(),
                employee_id=uuid4(),
                session_id=uuid4(),
                session_version=1,
                plan_permissions=frozenset(),
                request_id="probe",
            )

        probe_app.dependency_overrides[get_tenant_context] = _probe_tenant_context

        @probe_app.get("/_probe/tenant-db")
        async def _probe_tenant_db(tenant_session: TenantReadSession) -> dict[str, str]:
            db = (await tenant_session.execute(text("SELECT current_database()"))).scalar_one()
            return {"database": str(db)}

        with TestClient(probe_app) as probe_client:
            # 未选租户 -> 403 TENANT_SELECTION_REQUIRED
            r_no_tenant = probe_client.get("/_probe/tenant-db")
            assert r_no_tenant.status_code == 403
            assert ErrorResponse.model_validate(r_no_tenant.json()).code is ErrorCode.TENANT_SELECTION_REQUIRED

            # 各类不可用 / 维护中状态 -> 统一 {code, message, detail}
            cases: list[tuple[UUID, int, ErrorCode, dict[str, str] | None]] = [
                (uuid4(), 403, ErrorCode.TENANT_UNAVAILABLE, {"reason": "not_found"}),
                (id_provisioning, 403, ErrorCode.TENANT_UNAVAILABLE, {"reason": "not_ready"}),
                (id_failed, 403, ErrorCode.TENANT_UNAVAILABLE, {"reason": "not_ready"}),
                (id_disabled, 403, ErrorCode.TENANT_UNAVAILABLE, {"reason": "disabled"}),
                (id_maintenance, 503, ErrorCode.TENANT_MAINTENANCE, None),
                (id_rev_mismatch, 503, ErrorCode.TENANT_MAINTENANCE, None),
                (id_expired, 403, ErrorCode.TENANT_UNAVAILABLE, {"reason": "expired"}),
                (id_bad_marker, 500, ErrorCode.INTERNAL_ERROR, None),
            ]
            for tid, expected_status, expected_code, expected_detail in cases:
                resp = probe_client.get("/_probe/tenant-db", headers={"X-Probe-Tenant-Id": str(tid)})
                assert resp.status_code == expected_status
                parsed = ErrorResponse.model_validate(resp.json())
                assert parsed.code is expected_code
                assert parsed.message
                assert parsed.detail == expected_detail

            # 已就绪租户放行并路由到正确租户库
            r_ok = probe_client.get("/_probe/tenant-db", headers={"X-Probe-Tenant-Id": str(id_ready)})
            assert r_ok.status_code == 200
            assert r_ok.json() == {"database": db_ready}

            # 同源推导回归：覆写 get_platform_session 且将 app.state.settings 指向错误实例端口时，
            # 租户库连接仍必须从实际核对注释的 platform_session 推导，绝不连到 settings 中的异实例
            mismatch_probe = create_app(settings=test_settings)
            mismatch_probe.dependency_overrides[get_tenant_context] = _probe_tenant_context

            @mismatch_probe.get("/_probe/same-origin-tenant-db")
            async def _same_origin_route(tenant_session: TenantWriteSession) -> dict[str, str]:
                db = (await tenant_session.execute(text("SELECT current_database()"))).scalar_one()
                return {"database": str(db)}

            async def _override_platform_session() -> AsyncIterator[AsyncSession]:
                override_engine = create_platform_engine(platform_db_url)
                override_factory = create_platform_session_factory(override_engine)
                try:
                    async with override_factory() as sess:
                        yield sess
                finally:
                    await override_engine.dispose()

            mismatch_probe.dependency_overrides[get_platform_session] = _override_platform_session

            with TestClient(mismatch_probe) as mismatch_client:
                # 启动后篡改 app.state.settings 指向不可达实例，验证租户库依赖不读取它
                mismatch_probe.state.settings = Settings(
                    platform_database_url=SecretStr("postgresql+psycopg://wrong:wrong@127.0.0.1:1/wrong_platform"),
                    token_signing_key=test_settings.token_signing_key,
                    app_env=AppEnv.TEST,
                )
                r_same_origin = mismatch_client.get(
                    "/_probe/same-origin-tenant-db",
                    headers={"X-Probe-Tenant-Id": str(id_ready)},
                )
                assert r_same_origin.status_code == 200
                assert r_same_origin.json() == {"database": db_ready}

            # 即使中间件私自写入裸 request.state.current_tenant_id，未经第 5–9 步写入 TenantContext 的路由也必须被拒绝
            default_probe = create_app(settings=test_settings)

            @default_probe.middleware("http")
            async def _inject_state_tenant(
                request: Request,
                call_next: Callable[[Request], Awaitable[Response]],
            ) -> Response:
                raw_tid = request.headers.get("x-state-tenant-id")
                if raw_tid is not None:
                    request.state.current_tenant_id = UUID(raw_tid)
                return await call_next(request)

            @default_probe.get("/_probe/default-tenant-db")
            async def _default_probe_route(tenant_session: TenantReadSession) -> dict[str, str]:
                db = (await tenant_session.execute(text("SELECT current_database()"))).scalar_one()
                return {"database": str(db)}

            with TestClient(default_probe, raise_server_exceptions=False) as default_client:
                r_missing_state = default_client.get("/_probe/default-tenant-db")
                assert r_missing_state.status_code == 500

                r_with_raw_state = default_client.get(
                    "/_probe/default-tenant-db",
                    headers={"X-State-Tenant-Id": str(id_ready)},
                )
                assert r_with_raw_state.status_code == 500

            # 实时读取平台库状态（不缓存）：改为停用后下一请求立即被拒
            async def _disable_ready_tenant() -> None:
                platform_engine = create_platform_engine(platform_db_url)
                platform_factory = create_platform_session_factory(platform_engine)
                try:
                    async with platform_factory() as p_sess:
                        row = await p_sess.get(Tenant, id_ready)
                        assert row is not None
                        row.lifecycle_status = TenantLifecycleStatus.DISABLED
                        await p_sess.commit()
                finally:
                    await platform_engine.dispose()

            _run_async(_disable_ready_tenant())

            r_after_disable = probe_client.get("/_probe/tenant-db", headers={"X-Probe-Tenant-Id": str(id_ready)})
            assert r_after_disable.status_code == 403
            parsed_after = ErrorResponse.model_validate(r_after_disable.json())
            assert parsed_after.code is ErrorCode.TENANT_UNAVAILABLE
            assert parsed_after.detail == {"reason": "disabled"}


def test_app_startup_rejects_outdated_or_uninitialized_platform_schema_with_chinese_reason(
    platform_admin_url: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    expected_head = get_platform_schema_head()
    formatter = JsonLogFormatter()

    # 1. 平台库处于最新 head -> verify_platform_schema_head 返回 head 版本
    with temporary_platform_database(platform_admin_url) as (_db_name, current_db_url):

        async def _check_current_head() -> str:
            async_engine = create_platform_engine(current_db_url)
            try:
                return await verify_platform_schema_head(async_engine)
            finally:
                await async_engine.dispose()

        assert _run_async(_check_current_head()) == expected_head

    # 2. 平台库版本落后于 head -> Web 应用启动与直接调用 verify_platform_schema_head 均拒绝启动并输出安全 JSON 日志
    with temporary_platform_database(platform_admin_url) as (_db_name, outdated_db_url):
        sync_engine = create_engine(outdated_db_url, poolclass=NullPool)
        try:
            with sync_engine.connect() as conn:
                cfg = Config(str(ALEMBIC_INI), ini_section="platform")
                cfg.attributes["connection"] = conn
                command.downgrade(cfg, _PREVIOUS_PLATFORM_REVISION)
        finally:
            sync_engine.dispose()

        outdated_settings = Settings(
            platform_database_url=SecretStr(outdated_db_url),
            token_signing_key=SecretStr(secrets.token_hex(32)),
            app_env=AppEnv.TEST,
        )
        with (
            caplog.at_level(logging.ERROR),
            pytest.raises(PlatformSchemaVersionError, match="平台库迁移版本与代码不符") as app_exc,
            TestClient(create_app(settings=outdated_settings)),
        ):
            pass
        assert _PREVIOUS_PLATFORM_REVISION in str(app_exc.value)
        assert expected_head in str(app_exc.value)

        formatted_records = [json.loads(formatter.format(rec)) for rec in caplog.records]
        assert any(
            payload.get("expected_head") == expected_head
            and payload.get("current_revision") == _PREVIOUS_PLATFORM_REVISION
            for payload in formatted_records
        )

        async def _check_worker_helper() -> None:
            async_engine = create_platform_engine(outdated_db_url)
            try:
                verify_fn = cast(Callable[..., Awaitable[str]], verify_platform_schema_head)
                with pytest.raises(TypeError):
                    await verify_fn(async_engine, alembic_ini=ALEMBIC_INI)
                with pytest.raises(PlatformSchemaVersionError, match="拒绝启动"):
                    await verify_platform_schema_head(async_engine)
            finally:
                await async_engine.dispose()

        _run_async(_check_worker_helper())

    # 3. 空库（无 alembic_version 表）及 alembic_version 表为空 -> 同样以中文原因拒绝启动
    admin_url = make_url(platform_admin_url)
    empty_db = f"test_empty_plat_{uuid4().hex[:10]}"
    admin_engine = create_engine(admin_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
    created = False
    try:
        with admin_engine.connect() as conn:
            conn.execute(text(f'CREATE DATABASE "{empty_db}"'))
            created = True

        empty_url = admin_url.set(database=empty_db).render_as_string(hide_password=False)
        empty_settings = Settings(
            platform_database_url=SecretStr(empty_url),
            token_signing_key=SecretStr(secrets.token_hex(32)),
            app_env=AppEnv.TEST,
        )
        with (
            pytest.raises(PlatformSchemaVersionError, match="alembic_version"),
            TestClient(create_app(settings=empty_settings)),
        ):
            pass

        empty_table_engine = create_engine(empty_url, poolclass=NullPool)
        try:
            with empty_table_engine.begin() as conn:
                conn.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)"))
        finally:
            empty_table_engine.dispose()

        with (
            pytest.raises(PlatformSchemaVersionError, match="alembic_version 表为空"),
            TestClient(create_app(settings=empty_settings)),
        ):
            pass
    finally:
        if created:
            with admin_engine.connect() as conn:
                conn.execute(text(f'DROP DATABASE IF EXISTS "{empty_db}" WITH (FORCE)'))
        admin_engine.dispose()
