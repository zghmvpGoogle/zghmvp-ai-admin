"""策略版本递增、SAVEPOINT 嵌套事务安全性与提交后 pg_notify 通知测试（INV-12 / R0，真实 PG 18）。"""

import asyncio
import contextlib
import json
import logging
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg import sql as pg_sql
from sqlalchemy.engine import make_url

import app.modules.tenants.service as tenants_service
from app.auth.permission_engine import (
    AuthorizationInput,
    DepartmentClosure,
    EffectiveGrants,
    evaluate_effective_grants,
)
from app.auth.permissions import PermissionScope, list_permission_codes
from app.auth.policy_cache import GrantsCache
from app.auth.policy_version import (
    AUTH_POLICY_CHANNEL,
    PolicyChangePublisher,
    bump_policy_version,
    is_policy_version_locked,
)
from app.core.security import hash_password
from app.db.platform.accounts import PlatformAccount, PlatformAdmin, PlatformAdminStatus
from app.db.platform.plans import Plan, PlanStatus
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.platform.tenants import (
    ProvisioningStepKey,
    ProvisioningStepStatus,
    Tenant,
    TenantLifecycleStatus,
    TenantProvisioningStep,
)
from app.db.tenant.rbac import PolicyVersion
from app.modules.tenants.schemas import PROVISIONING_STEPS, TenantProvisionPayload
from app.tasks.app import sqlalchemy_url_to_psycopg_conninfo
from app.tenancy import (
    TenantEnginePool,
    dispose_all_tenant_engines,
    drop_tenant_database,
    open_tenant_session,
    tenant_database_name,
)
from tests.conftest import temporary_platform_database


def _make_sample_grants() -> EffectiveGrants:
    closure = DepartmentClosure.from_parent_map({"root": None})
    return evaluate_effective_grants(
        AuthorizationInput(
            employee_id="emp_probe",
            departments=closure,
            roles=(),
            assignments=(),
            deny_rules=(),
            plan_permissions=frozenset(),
        )
    )


async def _collect_notifies(
    conn: psycopg.AsyncConnection, *, timeout: float, expected_count: int | None = None
) -> list[dict[str, object]]:
    received: list[dict[str, object]] = []
    async with contextlib.aclosing(conn.notifies(timeout=timeout, stop_after=expected_count)) as stream:
        async for item in stream:
            parsed = json.loads(item.payload)
            assert isinstance(parsed, dict)
            received.append(parsed)
    return received


def test_inv12_commit_rollback_savepoint_and_notify_failure_degradation(
    platform_admin_url: str,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """INV-12 + R0：真实 PG 18 验证提交发 NOTIFY、回滚零通知、SAVEPOINT 嵌套回滚与失败降级告警。"""
    suffix = uuid4().hex[:6]
    tenant_code = f"inv12_{suffix}"
    db_name = tenant_database_name(tenant_code)
    tenant_id = uuid4()
    attempt_id = uuid4()
    emp_id = uuid4()
    sample_grants = _make_sample_grants()

    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):

        async def _scenario() -> None:
            engine = create_platform_engine(p_url)
            factory = create_platform_session_factory(engine)
            pool = TenantEnginePool()
            conninfo = sqlalchemy_url_to_psycopg_conninfo(make_url(p_url).render_as_string(hide_password=False))

            try:
                async with factory() as p_sess:
                    op = PlatformAccount(
                        username=f"op12_{suffix}",
                        display_name="运维员",
                        email=f"op12_{suffix}@example.com",
                        password_hash=hash_password("Pass#2026!"),
                        password_change_required=False,
                    )
                    adm = PlatformAccount(
                        username=f"adm12_{suffix}",
                        display_name="初始管理员",
                        email=f"adm12_{suffix}@example.com",
                        password_hash=hash_password("Pass#2026!"),
                        password_change_required=False,
                    )
                    plan = Plan(
                        code=f"plan12_{suffix}",
                        name="测试套餐",
                        status=PlanStatus.ENABLED,
                        permission_codes=list(list_permission_codes(scope=PermissionScope.TENANT)),
                    )
                    p_sess.add_all([op, adm, plan])
                    await p_sess.flush()
                    p_sess.add(PlatformAdmin(account_id=op.id, status=PlatformAdminStatus.ENABLED))
                    p_sess.add(
                        Tenant(
                            id=tenant_id,
                            code=tenant_code,
                            name="策略通知验证租户",
                            plan_id=plan.id,
                            lifecycle_status=TenantLifecycleStatus.PROVISIONING,
                            database_name=db_name,
                            initial_admin_account_id=adm.id,
                            provisioning_attempt_id=attempt_id,
                            initiated_by_account_id=op.id,
                        )
                    )
                    for step_num, step_key, _title in PROVISIONING_STEPS:
                        p_sess.add(
                            TenantProvisioningStep(
                                tenant_id=tenant_id,
                                step_number=step_num,
                                step_key=ProvisioningStepKey(step_key),
                                status=ProvisioningStepStatus.PENDING,
                            )
                        )
                    op_id = op.id
                    await p_sess.commit()

                assert await tenants_service.execute_tenant_provisioning(
                    platform_session_factory=factory,
                    payload=TenantProvisionPayload(
                        payload_version=1,
                        tenant_id=tenant_id,
                        attempt_id=attempt_id,
                        initiated_by_account_id=op_id,
                    ),
                    engine_pool=pool,
                )

                cache = GrantsCache(max_entries=100)
                cache.begin_calibration()
                cache.finish_calibration(ready_versions={tenant_id: 3})
                cache.set_connected(True)
                _, _, ep = cache.lookup_entry(tenant_id, emp_id)
                assert cache.store(tenant_id, emp_id, 3, sample_grants, epoch=ep) is True
                assert len(cache) == 1

                async with (
                    await psycopg.AsyncConnection.connect(conninfo, autocommit=True) as raw_listen_conn,
                    PolicyChangePublisher(platform_engine=engine, cache=cache) as publisher,
                ):
                    await raw_listen_conn.execute(
                        pg_sql.SQL("LISTEN {}").format(pg_sql.Identifier(AUTH_POLICY_CHANNEL))
                    )
                    # 清空此前可能残留在连接上的历史消息
                    _ = await _collect_notifies(raw_listen_conn, timeout=0.0)

                    # === 1. bump + commit：提交前不通知不淘汰，提交后 5s 内收到精确 JSON 且本地旧条目被淘汰 ===
                    async with (
                        factory() as p_sess,
                        open_tenant_session(tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
                    ):
                        v4 = await bump_policy_version(t_sess, tenant_id=tenant_id, publisher=publisher)
                        assert v4 == 4
                        assert is_policy_version_locked(t_sess) is True
                        # 未提交前不得提前淘汰本地缓存或发出 NOTIFY
                        assert cache.known(tenant_id) == 3
                        assert len(cache) == 1
                        assert await _collect_notifies(raw_listen_conn, timeout=0.0) == []

                        await t_sess.commit()
                        assert is_policy_version_locked(t_sess) is False

                    assert cache.known(tenant_id) == 4
                    assert len(cache) == 0
                    got_commit = await _collect_notifies(raw_listen_conn, timeout=5.0, expected_count=1)
                    assert got_commit == [{"tenant_id": str(tenant_id), "policy_version": 4}]

                    # 预热版本 4 的缓存项供后续回滚测试检验
                    _, _, ep4 = cache.lookup_entry(tenant_id, emp_id)
                    assert cache.store(tenant_id, emp_id, 4, sample_grants, epoch=ep4) is True
                    assert len(cache) == 1

                    # === 2. bump + 外层 rollback：1s 内零通知、零淘汰、已知版本仍为 4 ===
                    async with (
                        factory() as p_sess,
                        open_tenant_session(tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
                    ):
                        uncommitted_v = await bump_policy_version(t_sess, tenant_id=tenant_id, publisher=publisher)
                        assert uncommitted_v == 5
                        await t_sess.rollback()
                        assert is_policy_version_locked(t_sess) is False

                    assert cache.known(tenant_id) == 4
                    assert len(cache) == 1
                    assert await _collect_notifies(raw_listen_conn, timeout=1.0) == []

                    # === 3. R0 关键不变式 A：内层 SAVEPOINT bump 并释放，随后外层事务回滚 ===
                    async with (
                        factory() as p_sess,
                        open_tenant_session(tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
                    ):
                        # 先在外层事务执行查询开启根事务
                        cur_pv = await t_sess.get(PolicyVersion, 1)
                        assert cur_pv is not None
                        assert cur_pv.version == 4

                        async with t_sess.begin_nested():
                            sp_v = await bump_policy_version(t_sess, tenant_id=tenant_id, publisher=publisher)
                            assert sp_v >= 5

                        # SAVEPOINT 已释放，但外层根事务尚未提交：严禁提前淘汰或发 NOTIFY
                        assert cache.known(tenant_id) == 4
                        assert len(cache) == 1
                        assert await _collect_notifies(raw_listen_conn, timeout=0.05) == []

                        # 外层根事务回滚：上移到父事务节点的待发布版本必须随根事务一并丢弃
                        await t_sess.rollback()

                    assert cache.known(tenant_id) == 4
                    assert len(cache) == 1
                    assert await _collect_notifies(raw_listen_conn, timeout=1.0) == []

                    # 核对数据库持久版本号仍为 4
                    async with (
                        factory() as p_sess,
                        open_tenant_session(tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
                    ):
                        pv_check = await t_sess.get(PolicyVersion, 1)
                        assert pv_check is not None
                        assert pv_check.version == 4

                    # === 4. R0 关键不变式 B：外层事务 bump 后，内层 SAVEPOINT 再 bump 并回滚，最后外层事务提交 ===
                    async with (
                        factory() as p_sess,
                        open_tenant_session(tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
                    ):
                        outer_v = await bump_policy_version(t_sess, tenant_id=tenant_id, publisher=publisher)
                        assert outer_v == 5

                        nested_tx = await t_sess.begin_nested()
                        inner_v = await bump_policy_version(t_sess, tenant_id=tenant_id, publisher=publisher)
                        assert inner_v == 6
                        # 仅回滚内层 SAVEPOINT：不得误清外层已成功执行的 outer_v=5，也不得把已回滚的 6 泄露出去
                        await nested_tx.rollback()
                        assert is_policy_version_locked(t_sess) is True

                        await t_sess.commit()

                    assert cache.known(tenant_id) == 5
                    assert len(cache) == 0
                    got_sp_outer = await _collect_notifies(raw_listen_conn, timeout=5.0, expected_count=1)
                    assert got_sp_outer == [{"tenant_id": str(tenant_id), "policy_version": 5}]

                    # === 4b. B6 关键不变式：外层无 bump、仅在内层 SAVEPOINT 内 bump 并释放，随后根事务提交 ===
                    _, _, ep5 = cache.lookup_entry(tenant_id, emp_id)
                    assert cache.store(tenant_id, emp_id, 5, sample_grants, epoch=ep5) is True
                    assert len(cache) == 1

                    async with (
                        factory() as p_sess,
                        open_tenant_session(tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
                    ):
                        # 开启外层根事务但不调用 bump_policy_version
                        pv_before_sp = await t_sess.get(PolicyVersion, 1)
                        assert pv_before_sp is not None
                        assert pv_before_sp.version == 5

                        async with t_sess.begin_nested():
                            only_sp_v = await bump_policy_version(t_sess, tenant_id=tenant_id, publisher=publisher)
                            assert only_sp_v == 6

                        # SAVEPOINT 释放后、外层根事务 commit 前：旧缓存项仍保留且零 NOTIFY 发出
                        assert cache.known(tenant_id) == 5
                        assert len(cache) == 1
                        assert await _collect_notifies(raw_listen_conn, timeout=0.05) == []

                        # 提交外层根事务：_merge_tx_bumps 上移的待发布版本触发本地淘汰与单条精确 NOTIFY
                        await t_sess.commit()

                    assert cache.known(tenant_id) == 6
                    assert len(cache) == 0
                    got_sp_only_commit = await _collect_notifies(raw_listen_conn, timeout=5.0, expected_count=1)
                    assert got_sp_only_commit == [{"tenant_id": str(tenant_id), "policy_version": 6}]
                    assert await _collect_notifies(raw_listen_conn, timeout=0.2) == []

                    # === 5. NOTIFY 发送失败受控降级：已提交数据不回滚、不抛异常、本地缓存已推进且记录中文告警 ===
                    async def _broken_notify(_tid: UUID, _ver: int) -> None:
                        raise psycopg.OperationalError("模拟平台通知连接闪断")

                    monkeypatch.setattr(publisher, "_notify", _broken_notify)
                    caplog.set_level(logging.WARNING, logger="app.auth.policy_version")
                    caplog.clear()

                    async with (
                        factory() as p_sess,
                        open_tenant_session(tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
                    ):
                        v_degraded = await bump_policy_version(t_sess, tenant_id=tenant_id, publisher=publisher)
                        assert v_degraded == 7
                        await t_sess.commit()

                # 退出 async with publisher 后，在途 _safe_notify 任务已排空且捕获降级告警
                assert cache.known(tenant_id) == 7
                assert any(
                    "授权策略变更通知发送失败，其他实例将在周期校准后收敛" in rec.getMessage() for rec in caplog.records
                )
                async with (
                    factory() as p_sess,
                    open_tenant_session(tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
                ):
                    pv_final = await t_sess.get(PolicyVersion, 1)
                    assert pv_final is not None
                    assert pv_final.version == 7
            finally:
                await pool.dispose_all()
                await dispose_all_tenant_engines()
                with contextlib.suppress(Exception):
                    await drop_tenant_database(
                        engine.url,
                        tenant_id=tenant_id,
                        tenant_code=tenant_code,
                        database_name=db_name,
                    )
                await engine.dispose()

        asyncio.run(_scenario())
