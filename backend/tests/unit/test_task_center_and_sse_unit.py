"""任务中心与 SSE 实时通道核心纯逻辑单元测试（#102：节流、元数据校验、事件帧编码、过滤与队列溢出）。"""

import asyncio
import contextlib
import logging
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

import app.notifications.sse as sse_mod
from app.auth.permissions import PLATFORM_TASK_READ, TASK_ITEM_READ
from app.core.task_types import TaskStatus
from app.db.platform.auth_sessions import SessionType
from app.notifications.sse import (
    SSE_MAX_PAYLOAD_BYTES,
    SseConfigVersions,
    SseConnection,
    SseEvent,
    SseHub,
    SsePermissionsChangedEvent,
    SseTaskUpdatedData,
    SseTaskUpdatedEvent,
    build_sse_notify_payload,
    encode_sse_frame,
    should_deliver_sse_event,
)
from app.tasks.task_center import (
    TaskCenterMeta,
    compute_progress_percent,
    should_flush_progress,
)


def test_task_center_meta_validation_and_roundtrip() -> None:
    account_id = uuid4()
    employee_id = uuid4()
    meta = TaskCenterMeta(
        kind="exports.generate",
        title="导出员工列表",
        initiator_account_id=account_id,
        initiator_employee_id=employee_id,
        subject_type="export_job",
        subject_id="exp-1",
        progress_total=100,
    )
    restored = TaskCenterMeta.from_storage_dict(meta.to_storage_dict())
    assert restored.kind == "exports.generate"
    assert restored.title == "导出员工列表"
    assert restored.initiator_account_id == account_id
    assert restored.initiator_employee_id == employee_id

    with pytest.raises(ValidationError, match="未在任务中心登记"):
        TaskCenterMeta(kind="unregistered.kind", title="非法任务")

    with pytest.raises(ValidationError):
        TaskCenterMeta(kind="exports.generate", title="   ")


def test_progress_percent_and_throttle_rules() -> None:
    assert compute_progress_percent(0, None) is None
    assert compute_progress_percent(0, 0) is None
    assert compute_progress_percent(50, 200) == 25
    assert compute_progress_percent(300, 200) == 100

    # 小幅变化（<500 行且 <5%，阶段不变）应被节流跳过
    assert (
        should_flush_progress(
            previous_done=100,
            previous_total=10000,
            previous_stage_label="读取中",
            new_done=200,
            new_total=10000,
            new_stage_label="读取中",
        )
        is False
    )
    # 行数变化 >= 500 -> 立即刷新
    assert (
        should_flush_progress(
            previous_done=100,
            previous_total=100000,
            previous_stage_label="读取中",
            new_done=600,
            new_total=100000,
            new_stage_label="读取中",
        )
        is True
    )
    # 进度变化 >= 5% -> 立即刷新
    assert (
        should_flush_progress(
            previous_done=0,
            previous_total=100,
            previous_stage_label="读取中",
            new_done=5,
            new_total=100,
            new_stage_label="读取中",
        )
        is True
    )
    # 阶段变化 -> 立即刷新
    assert (
        should_flush_progress(
            previous_done=10,
            previous_total=100,
            previous_stage_label="读取中",
            new_done=10,
            new_total=100,
            new_stage_label="生成中",
        )
        is True
    )


def test_sse_frame_encoding_payload_size_limit_and_delivery_isolation() -> None:
    tenant_a = uuid4()
    tenant_b = uuid4()
    acc_owner = uuid4()
    acc_admin = uuid4()
    acc_other = uuid4()
    now = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)

    evt = SseTaskUpdatedEvent(
        tenant_id=tenant_a,
        session_version=2,
        emitted_at=now,
        data=SseTaskUpdatedData(
            task_id=uuid4(),
            kind="exports.generate",
            status=TaskStatus.RUNNING,
            state_version=2,
            progress_percent=50,
            subject_type="export_job",
            subject_id="exp-1",
        ),
    )
    frame = encode_sse_frame(evt).decode("utf-8")
    assert frame.startswith("event: task.updated\ndata: ")
    assert frame.endswith("\n\n")

    # 超过 2 KB 载荷直接拒绝
    with pytest.raises(ValueError, match=str(SSE_MAX_PAYLOAD_BYTES)):
        build_sse_notify_payload(
            target_scope="tenant",
            tenant_id=tenant_a,
            event_type="task.updated",
            data={"oversized": "x" * 3000},
        )

    # 发起人（即使无 task:item:read）在租户 A 应收到
    assert should_deliver_sse_event(
        conn_session_type=SessionType.TENANT,
        conn_tenant_id=tenant_a,
        conn_account_id=acc_owner,
        conn_capabilities=set(),
        target_scope="tenant",
        target_tenant_id=tenant_a,
        target_account_ids={acc_owner},
        required_capability=TASK_ITEM_READ,
    )
    # 同一账号在租户 B 或平台管理会话绝不收到租户 A 事件
    assert not should_deliver_sse_event(
        conn_session_type=SessionType.TENANT,
        conn_tenant_id=tenant_b,
        conn_account_id=acc_owner,
        conn_capabilities={TASK_ITEM_READ},
        target_scope="tenant",
        target_tenant_id=tenant_a,
        target_account_ids={acc_owner},
        required_capability=TASK_ITEM_READ,
    )
    assert not should_deliver_sse_event(
        conn_session_type=SessionType.PLATFORM,
        conn_tenant_id=None,
        conn_account_id=acc_owner,
        conn_capabilities={PLATFORM_TASK_READ},
        target_scope="tenant",
        target_tenant_id=tenant_a,
        target_account_ids={acc_owner},
        required_capability=TASK_ITEM_READ,
    )
    # 同租户持有 task:item:read 的管理员应收到；无该权限的其他员工不应收到
    assert should_deliver_sse_event(
        conn_session_type=SessionType.TENANT,
        conn_tenant_id=tenant_a,
        conn_account_id=acc_admin,
        conn_capabilities={TASK_ITEM_READ},
        target_scope="tenant",
        target_tenant_id=tenant_a,
        target_account_ids={acc_owner},
        required_capability=TASK_ITEM_READ,
    )
    assert not should_deliver_sse_event(
        conn_session_type=SessionType.TENANT,
        conn_tenant_id=tenant_a,
        conn_account_id=acc_other,
        conn_capabilities=set(),
        target_scope="tenant",
        target_tenant_id=tenant_a,
        target_account_ids={acc_owner},
        required_capability=TASK_ITEM_READ,
    )


def test_sse_bounded_queue_overflow_emits_resync_required() -> None:
    """B5：有界队列溢出时丢弃积压事件并推送 resync_required(reason='overflow') 后关闭。"""

    async def _exercise() -> None:
        from sqlalchemy.ext.asyncio import create_async_engine

        dummy_engine = create_async_engine("postgresql+psycopg://localhost/unused")
        try:
            hub = SseHub(platform_engine=dummy_engine)
            now = datetime.now(UTC)
            conn = hub.open_connection(
                session_id=uuid4(),
                session_version=1,
                account_id=uuid4(),
                session_type=SessionType.PLATFORM,
                tenant_id=None,
                employee_id=None,
                capabilities={PLATFORM_TASK_READ},
                access_token_expires_at=now + timedelta(minutes=5),
                policy_version=None,
                config_versions=SseConfigVersions(platform=1, tenant=None),
                queue_maxsize=2,
            )
            # 队列已有 1 条 ready；再推 1 条填满，第 3 条触发溢出
            sample = SseTaskUpdatedEvent(
                tenant_id=None,
                session_version=1,
                emitted_at=now,
                data=SseTaskUpdatedData(
                    task_id=uuid4(),
                    kind="tenants.provision",
                    status=TaskStatus.RUNNING,
                    state_version=2,
                    progress_percent=33,
                    subject_type="tenant",
                    subject_id="t1",
                ),
            )
            hub.enqueue_event(conn, sample)
            hub.enqueue_event(conn, sample)

            assert conn.overflowed is True
            assert conn.closed is True
            queued = conn.queue.get_nowait()
            assert queued is not None
            assert queued.event.type == "resync_required"
            assert queued.event.data.reason == "overflow"
            assert queued.close_after is True
        finally:
            await dummy_engine.dispose()

    asyncio.run(_exercise())


class _FakeScalarResult:
    def __init__(self, value: object) -> None:
        self._value = value

    def scalar_one_or_none(self) -> object:
        return self._value


class _FakeAsyncSession:
    def __init__(self, *, plan_permissions: list[str] | None = None, execute_error: Exception | None = None) -> None:
        self._plan_permissions = plan_permissions if plan_permissions is not None else [TASK_ITEM_READ]
        self._execute_error = execute_error
        self.rolled_back = False

    async def __aenter__(self) -> _FakeAsyncSession:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    async def execute(self, *_args: object, **_kwargs: object) -> _FakeScalarResult:
        if self._execute_error is not None:
            raise self._execute_error
        return _FakeScalarResult(self._plan_permissions)

    def in_transaction(self) -> bool:
        return True

    async def rollback(self) -> None:
        self.rolled_back = True


class _FakeGrants:
    def __init__(self, permissions: set[str]) -> None:
        self._permissions = permissions

    def has_permission_anywhere(self, code: str) -> bool:
        return code in self._permissions


def _drain_queued_events(conn: SseConnection) -> list[SseEvent]:
    items: list[SseEvent] = []
    while not conn.queue.empty():
        queued = conn.queue.get_nowait()
        if queued is not None:
            items.append(queued.event)
    return items


def test_sse_refresh_tenant_capabilities_normal_path_updates_caps_and_notifies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D2 正常路径：重算租户能力集合后更新 conn.capabilities、推送 permissions.changed 并正确投递受限事件。"""

    async def _exercise() -> None:
        from sqlalchemy.ext.asyncio import create_async_engine

        dummy_engine = create_async_engine("postgresql+psycopg://localhost/unused")
        try:
            now = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)
            tenant_id = uuid4()
            emp_granted = uuid4()
            emp_revoked = uuid4()
            acc_granted = uuid4()
            acc_revoked = uuid4()
            acc_other = uuid4()

            hub = SseHub(platform_engine=dummy_engine, clock=lambda: now)
            monkeypatch.setattr(hub, "_platform_session_factory", lambda: _FakeAsyncSession())

            @contextlib.asynccontextmanager
            async def _fake_open_tenant_session(*_a: object, **_kw: object) -> AsyncGenerator[_FakeAsyncSession]:
                yield _FakeAsyncSession()

            async def _fake_load_grants(_ts: object, *, employee_id: UUID, **_kw: object) -> _FakeGrants:
                if employee_id == emp_granted:
                    return _FakeGrants({TASK_ITEM_READ})
                return _FakeGrants(set())

            monkeypatch.setattr(sse_mod, "open_tenant_session", _fake_open_tenant_session)
            monkeypatch.setattr(sse_mod, "load_tenant_grants", _fake_load_grants)

            conn_granted = hub.open_connection(
                session_id=uuid4(),
                session_version=1,
                account_id=acc_granted,
                session_type=SessionType.TENANT,
                tenant_id=tenant_id,
                employee_id=emp_granted,
                capabilities=set(),
                access_token_expires_at=now + timedelta(minutes=5),
                policy_version=1,
                config_versions=SseConfigVersions(platform=1, tenant=1),
            )
            conn_revoked = hub.open_connection(
                session_id=uuid4(),
                session_version=1,
                account_id=acc_revoked,
                session_type=SessionType.TENANT,
                tenant_id=tenant_id,
                employee_id=emp_revoked,
                capabilities={TASK_ITEM_READ},
                access_token_expires_at=now + timedelta(minutes=5),
                policy_version=1,
                config_versions=SseConfigVersions(platform=1, tenant=1),
            )
            # 清掉建连首帧 ready
            _drain_queued_events(conn_granted)
            _drain_queued_events(conn_revoked)

            await hub._refresh_tenant_capabilities_and_notify(tenant_id, policy_version=2)

            assert conn_granted.closed is False
            assert conn_revoked.closed is False
            assert conn_granted.capabilities == {TASK_ITEM_READ}
            assert conn_revoked.capabilities == set()

            evts_granted = _drain_queued_events(conn_granted)
            evts_revoked = _drain_queued_events(conn_revoked)
            assert [e.type for e in evts_granted] == ["permissions.changed"]
            assert isinstance(evts_granted[0], SsePermissionsChangedEvent)
            assert evts_granted[0].data.policy_version == 2
            assert [e.type for e in evts_revoked] == ["permissions.changed"]
            assert isinstance(evts_revoked[0], SsePermissionsChangedEvent)
            assert evts_revoked[0].data.policy_version == 2

            # 需要 task:item:read 的他人任务事件仅投递给仍持有该能力的连接
            payload = build_sse_notify_payload(
                target_scope="tenant",
                tenant_id=tenant_id,
                event_type="task.updated",
                data=SseTaskUpdatedData(
                    task_id=uuid4(),
                    kind="exports.generate",
                    status=TaskStatus.RUNNING,
                    state_version=2,
                    progress_percent=40,
                    subject_type="export_job",
                    subject_id="exp-normal",
                ),
                account_ids=[acc_other],
                required_capability=TASK_ITEM_READ,
            )
            hub._handle_sse_event_notify(payload)

            assert [e.type for e in _drain_queued_events(conn_granted)] == ["task.updated"]
            assert _drain_queued_events(conn_revoked) == []
        finally:
            await dummy_engine.dispose()

    asyncio.run(_exercise())


@pytest.mark.parametrize("failure_stage", ["load_grants", "open_tenant_session"])
def test_sse_refresh_tenant_capabilities_failure_clears_caps_keeps_conn_notifies_and_redacts_logs(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure_stage: str,
) -> None:
    """D2 失败路径：重算异常时清空能力、保持连接并推送变更通知，阻止旧能力事件且日志不泄原文。"""
    leaked_secret = "postgresql://sse_user:SseSecret#2026!@10.0.0.8:5432/tenant_alpha"

    async def _exercise() -> None:
        from sqlalchemy.ext.asyncio import create_async_engine

        dummy_engine = create_async_engine("postgresql+psycopg://localhost/unused")
        try:
            now = datetime(2026, 12, 14, 10, 5, tzinfo=UTC)
            tenant_id = uuid4()
            acc_id = uuid4()
            acc_other = uuid4()
            emp_id = uuid4()

            hub = SseHub(platform_engine=dummy_engine, clock=lambda: now)
            monkeypatch.setattr(hub, "_platform_session_factory", lambda: _FakeAsyncSession())

            if failure_stage == "open_tenant_session":

                @contextlib.asynccontextmanager
                async def _boom_open_tenant_session(*_a: object, **_kw: object) -> AsyncGenerator[_FakeAsyncSession]:
                    raise RuntimeError(f"tenant connect failed: {leaked_secret}")
                    yield _FakeAsyncSession()  # pragma: no cover

                monkeypatch.setattr(sse_mod, "open_tenant_session", _boom_open_tenant_session)
            else:

                @contextlib.asynccontextmanager
                async def _ok_open_tenant_session(*_a: object, **_kw: object) -> AsyncGenerator[_FakeAsyncSession]:
                    yield _FakeAsyncSession()

                async def _boom_load_grants(*_a: object, **_kw: object) -> _FakeGrants:
                    raise RuntimeError(f"grants load failed: {leaked_secret}")

                monkeypatch.setattr(sse_mod, "open_tenant_session", _ok_open_tenant_session)
                monkeypatch.setattr(sse_mod, "load_tenant_grants", _boom_load_grants)

            conn = hub.open_connection(
                session_id=uuid4(),
                session_version=3,
                account_id=acc_id,
                session_type=SessionType.TENANT,
                tenant_id=tenant_id,
                employee_id=emp_id,
                capabilities={TASK_ITEM_READ},
                access_token_expires_at=now + timedelta(minutes=5),
                policy_version=4,
                config_versions=SseConfigVersions(platform=1, tenant=1),
            )
            _drain_queued_events(conn)

            with caplog.at_level(logging.WARNING, logger=sse_mod.logger.name):
                await hub._refresh_tenant_capabilities_and_notify(tenant_id, policy_version=5)

            # 1) 能力集合已清空，绝不保留旧的 task:item:read
            assert conn.capabilities == set()
            assert conn.capabilities_stale is True
            # 2) 连接保持打开，不得裸关闭
            assert conn.closed is False
            # 3) permissions.changed 仍已入队通知前端刷新
            evts = _drain_queued_events(conn)
            assert [e.type for e in evts] == ["permissions.changed"]
            assert isinstance(evts[0], SsePermissionsChangedEvent)
            assert evts[0].data.policy_version == 5
            assert evts[0].session_version == 3
            # 4) 需要 task:item:read 的他人任务事件不再投递
            restricted_payload = build_sse_notify_payload(
                target_scope="tenant",
                tenant_id=tenant_id,
                event_type="task.updated",
                data=SseTaskUpdatedData(
                    task_id=uuid4(),
                    kind="exports.generate",
                    status=TaskStatus.RUNNING,
                    state_version=2,
                    progress_percent=80,
                    subject_type="export_job",
                    subject_id="exp-restricted",
                ),
                account_ids=[acc_other],
                required_capability=TASK_ITEM_READ,
            )
            hub._handle_sse_event_notify(restricted_payload)
            assert _drain_queued_events(conn) == []
            # 5) 日志记录告警但不包含异常原文与口令
            assert caplog.records
            for record in caplog.records:
                assert leaked_secret not in record.getMessage()
                assert "SseSecret#2026!" not in record.getMessage()
                assert record.exc_info is None
                assert getattr(record, "error_type", None) == "RuntimeError"
        finally:
            await dummy_engine.dispose()

    asyncio.run(_exercise())


def test_d2_stale_capabilities_self_heal_on_periodic_calibration_and_stay_empty_on_retry_failure(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """D2 周期校准自愈：能力重算失败标记 capabilities_stale=True；周期校准时仅对脏连接重算，
    重算再失败维持清空且日志脱敏，数据库恢复后自动恢复最新能力且正常路径零额外查询。"""
    import app.notifications.sse as sse_mod

    async def _exercise() -> None:
        from sqlalchemy.ext.asyncio import create_async_engine

        dummy_engine = create_async_engine("postgresql+psycopg://localhost/unused")
        try:
            tenant_id = uuid4()
            emp_id = uuid4()
            acc_id = uuid4()
            acc_other = uuid4()
            now = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
            hub = SseHub(platform_engine=dummy_engine, clock=lambda: now)
            conn = hub.open_connection(
                session_id=uuid4(),
                session_version=1,
                account_id=acc_id,
                session_type=SessionType.TENANT,
                tenant_id=tenant_id,
                employee_id=emp_id,
                capabilities={TASK_ITEM_READ},
                access_token_expires_at=now + timedelta(minutes=10),
                policy_version=1,
                config_versions=SseConfigVersions(platform=1, tenant=1),
            )
            _drain_queued_events(conn)

            open_calls = 0

            class _FakePlatformResult:
                def scalar_one_or_none(self) -> list[str]:
                    return [TASK_ITEM_READ]

            class _FakePlatformSession:
                async def __aenter__(self) -> _FakePlatformSession:
                    return self

                async def __aexit__(self, *_args: object) -> None:
                    return None

                async def execute(self, _stmt: object) -> _FakePlatformResult:
                    return _FakePlatformResult()

                def in_transaction(self) -> bool:
                    return False

            class _FakeTenantSession:
                async def __aenter__(self) -> _FakeTenantSession:
                    return self

                async def __aexit__(self, *_args: object) -> None:
                    return None

                def in_transaction(self) -> bool:
                    return False

                async def rollback(self) -> None:
                    return None

            @contextlib.asynccontextmanager
            async def _fake_open_tenant_session(
                _tid: UUID, *, platform_session: object, engine_pool: object
            ) -> AsyncGenerator[_FakeTenantSession]:
                nonlocal open_calls
                open_calls += 1
                yield _FakeTenantSession()

            class _FakeGrants:
                def __init__(self, perms: set[str]) -> None:
                    self._perms = perms

                def has_permission_anywhere(self, code: str) -> bool:
                    return code in self._perms

            mode = "fail"
            leaked_secret = "postgresql://sse_user:CalibSecret#2026!@10.0.0.9:5432/tenant_x"

            async def _fake_load_tenant_grants(*_args: object, **_kwargs: object) -> _FakeGrants:
                if mode == "fail":
                    raise RuntimeError(f"temporary db error: {leaked_secret}")
                return _FakeGrants({TASK_ITEM_READ})

            monkeypatch.setattr(hub, "_platform_session_factory", lambda: _FakePlatformSession())
            monkeypatch.setattr(sse_mod, "open_tenant_session", _fake_open_tenant_session)
            monkeypatch.setattr(sse_mod, "load_tenant_grants", _fake_load_tenant_grants)

            # 0) 健康连接（capabilities_stale=False）走 _recompute_stale_tenant_capabilities 零额外查询
            assert conn.capabilities_stale is False
            await hub._recompute_stale_tenant_capabilities()
            assert open_calls == 0

            # 1) 策略变更触发重算失败 -> 清空能力并置 capabilities_stale=True
            await hub._refresh_tenant_capabilities_and_notify(tenant_id, policy_version=2)
            assert conn.capabilities == set()
            assert conn.capabilities_stale is True
            _drain_queued_events(conn)

            # 2) 周期校准重试仍然失败 -> 维持清空与脏标记，日志仅记 error_type 不泄密
            caplog.clear()
            with caplog.at_level(logging.WARNING, logger=sse_mod.logger.name):
                await hub._recompute_stale_tenant_capabilities()
            assert conn.capabilities == set()
            assert conn.capabilities_stale is True
            assert caplog.records
            for rec in caplog.records:
                assert leaked_secret not in rec.getMessage()
                assert "CalibSecret#2026!" not in rec.getMessage()
                assert rec.exc_info is None
                assert getattr(rec, "error_type", None) == "RuntimeError"

            # 3) 数据库恢复后周期校准重试成功 -> 恢复能力并清除脏标记，后续能力广播事件重新投递
            mode = "ok"
            await hub._recompute_stale_tenant_capabilities()
            assert conn.capabilities == {TASK_ITEM_READ}
            assert conn.capabilities_stale is False

            # 4) 再次调用周期校准无脏连接 -> 不再产生额外查询
            calls_after_heal = open_calls
            await hub._recompute_stale_tenant_capabilities()
            assert open_calls == calls_after_heal

            payload = build_sse_notify_payload(
                target_scope="tenant",
                tenant_id=tenant_id,
                event_type="task.updated",
                data=SseTaskUpdatedData(
                    task_id=uuid4(),
                    kind="exports.generate",
                    status=TaskStatus.SUCCEEDED,
                    state_version=3,
                    progress_percent=100,
                    subject_type="export_job",
                    subject_id="exp-healed",
                ),
                account_ids=[acc_other],
                required_capability=TASK_ITEM_READ,
            )
            hub._handle_sse_event_notify(payload)
            assert [e.type for e in _drain_queued_events(conn)] == ["task.updated"]
        finally:
            await dummy_engine.dispose()

    asyncio.run(_exercise())
