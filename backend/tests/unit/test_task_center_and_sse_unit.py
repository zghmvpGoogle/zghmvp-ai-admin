"""任务中心与 SSE 实时通道核心纯逻辑单元测试（#102：节流、元数据校验、事件帧编码、过滤与队列溢出）。"""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.auth.permissions import PLATFORM_TASK_READ, TASK_ITEM_READ
from app.core.task_types import TaskStatus
from app.db.platform.auth_sessions import SessionType
from app.notifications.sse import (
    SSE_MAX_PAYLOAD_BYTES,
    SseConfigVersions,
    SseHub,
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
