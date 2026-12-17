"""第二批交付整改（BL-004 / BL-009B / BL-036 / BL-047）后端纯单元测试（红绿 TDD）。"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from procrastinate import PsycopgConnector
from procrastinate.exceptions import UniqueViolation as ProcrastinateUniqueViolation
from procrastinate.manager import LOCK_CONSTRAINT
from pydantic import ValidationError

from app.core.errors import AppError, ErrorCode
from app.core.task_types import TaskStatus
from app.db.platform.auth_sessions import SessionType
from app.db.tenant.analysis import AnalysisScheduleRun, AnalysisScheduleRunStatus
from app.engine.analytics.plan import Parameter
from app.modules.analysis import derived_service, reports_service, schedules_service
from app.modules.analysis import phase2_deliverables_schemas as p2d
from app.notifications.sse import SseConnection, SseHub
from app.tasks import scheduler as scheduler_mod
from app.tasks import task_center

# ---------------------------------------------------------------------------
# BL-047: task_center 终态跳过守卫
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("terminal_status", [TaskStatus.SUCCEEDED.value, TaskStatus.FAILED.value])
def test_mark_running_by_job_id_skips_terminal_dispatch(terminal_status: str) -> None:
    """已处于 SUCCEEDED / FAILED 终态的记录不得被延迟的 mark_running_by_job_id 回退为 running。"""
    finished_at = datetime(2026, 12, 17, 10, 0, tzinfo=UTC)
    dispatch = SimpleNamespace(
        status=terminal_status,
        started_at=datetime(2026, 12, 17, 9, 59, tzinfo=UTC),
        finished_at=finished_at,
        error_message="既有终态说明" if terminal_status == TaskStatus.FAILED.value else None,
        retryable=False,
        attempts=2,
        state_version=5,
        updated_at=finished_at,
    )
    platform_session = AsyncMock()
    with (
        patch.object(task_center, "_find_dispatch_by_job_id_for_update", AsyncMock(return_value=dispatch)),
        patch.object(task_center, "emit_task_updated_after_commit", AsyncMock()) as mock_emit,
    ):
        res = asyncio.run(
            task_center.mark_running_by_job_id(
                platform_session,
                procrastinate_job_id=42,
                clock=lambda: datetime(2026, 12, 17, 10, 5, tzinfo=UTC),
            )
        )

    assert res is dispatch
    assert dispatch.status == terminal_status
    assert dispatch.finished_at == finished_at
    assert dispatch.attempts == 2
    assert dispatch.state_version == 5
    platform_session.flush.assert_not_called()
    mock_emit.assert_not_called()


# ---------------------------------------------------------------------------
# BL-047: SSE capabilities_stale 递增 epoch 竞态防护
# ---------------------------------------------------------------------------


def test_sse_recompute_stale_capabilities_preserves_stale_when_newer_invalidation_arrives() -> None:
    """异步重算 load_tenant_grants 期间若有新权限变更到达，旧结果不得把 capabilities_stale 覆写为 False。"""
    tenant_id = uuid4()
    employee_id = uuid4()
    account_id = uuid4()
    session_id = uuid4()

    fake_platform_session = AsyncMock()
    fake_platform_session.execute = AsyncMock(
        return_value=SimpleNamespace(scalar_one_or_none=lambda: ["task.item.read"])
    )
    fake_platform_session.in_transaction = MagicMock(return_value=False)

    @asynccontextmanager
    async def _fake_platform_cm() -> AsyncGenerator[AsyncMock]:
        yield fake_platform_session

    fake_tenant_session = AsyncMock()
    fake_tenant_session.in_transaction = MagicMock(return_value=False)

    @asynccontextmanager
    async def _fake_open_tenant(*_args: object, **_kwargs: object) -> AsyncGenerator[AsyncMock]:
        yield fake_tenant_session

    hub = SseHub(platform_engine=MagicMock())
    hub._platform_session_factory = MagicMock(side_effect=_fake_platform_cm)  # type: ignore[assignment]
    conn = SseConnection(
        connection_id="conn-1",
        session_id=session_id,
        session_version=1,
        account_id=account_id,
        session_type=SessionType.TENANT,
        tenant_id=tenant_id,
        employee_id=employee_id,
        capabilities=set(),
        access_token_expires_at=datetime(2026, 12, 18, tzinfo=UTC),
    )
    conn.capabilities_stale = True
    hub._connections[conn.connection_id] = conn
    hub._by_tenant.setdefault(tenant_id, set()).add(conn.connection_id)

    async def _slow_load_grants(*_args: object, **_kwargs: object) -> SimpleNamespace:
        # 模拟在等待租户库返回旧授权期间，收到新一轮策略变更使连接再次失效
        conn.capabilities_stale = True
        return SimpleNamespace(has_permission_anywhere=lambda code: code == "task.item.read")

    with (
        patch("app.notifications.sse.open_tenant_session", side_effect=_fake_open_tenant),
        patch("app.notifications.sse.load_tenant_grants", side_effect=_slow_load_grants),
    ):
        asyncio.run(hub._recompute_stale_tenant_capabilities())

    assert conn.capabilities_stale is True
    assert conn.capabilities == set()


# ---------------------------------------------------------------------------
# BL-047: scheduler 空配额 warning 与真实冲突锁跳过目标
# ---------------------------------------------------------------------------


def test_scheduler_logs_warning_on_empty_quota_and_skips_actual_conflicting_lock(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """空配额应记录 warning；事务内实际冲突锁与 peek 锁不同时应跳过真实冲突锁而非陈旧 peek 锁。"""
    tenant_id = str(uuid4())
    captured_skip_locks: list[list[str]] = []
    peek_calls = 0
    select_calls = 0

    class _FakeCursor:
        async def fetchone(self) -> tuple[bool]:
            return (True,)

    class _FakeConnection:
        @asynccontextmanager
        async def transaction(self) -> AsyncGenerator[None]:
            yield

        async def execute(self, *_args: object, **_kwargs: object) -> _FakeCursor:
            return _FakeCursor()

    class _FakePool:
        @asynccontextmanager
        async def connection(self) -> AsyncGenerator[_FakeConnection]:
            yield _FakeConnection()

    class _FakeConnector(PsycopgConnector):
        def __init__(self) -> None:
            self._fake_pool = _FakePool()

        @property
        def pool(self) -> _FakePool:  # ty: ignore[incompatible-property-override]
            return self._fake_pool

        async def execute_query_all_async_with_connection(
            self,
            connection: object,
            query: str,
            **arguments: object,
        ) -> list[dict[str, object]]:
            del connection
            nonlocal peek_calls, select_calls
            if query == scheduler_mod._PEEK_CANDIDATE:
                peek_calls += 1
                raw_skip = arguments["skip_locks"]
                assert isinstance(raw_skip, list)
                captured_skip_locks.append([str(x) for x in raw_skip])
                if peek_calls == 1:
                    return [
                        {
                            "id": 101,
                            "task_name": scheduler_mod.TENANT_CONCURRENCY_LIMITED_TASKS[0],
                            "lock": "stale-peek-lock",
                            "tenant_id": tenant_id,
                        }
                    ]
                if peek_calls == 2:
                    return [
                        {
                            "id": 103,
                            "task_name": scheduler_mod.TENANT_CONCURRENCY_LIMITED_TASKS[0],
                            "lock": "free-lock",
                            "tenant_id": tenant_id,
                        }
                    ]
                return []
            if query == scheduler_mod._TENANT_ACTIVE_QUOTA:
                # 故意返回空配额列表以验证 warning 日志
                return []
            if query == scheduler_mod._SELECT_LIMITED_CANDIDATE_FOR_TENANT:
                select_calls += 1
                if select_calls == 1:
                    # 事务内实际待领行与 peek 不同，持有 actual-conflict-lock
                    return [{"id": 102, "lock": "actual-conflict-lock"}]
                return [{"id": 103, "lock": "free-lock"}]
            if query == scheduler_mod._CLAIM_LIMITED_BY_ID:
                if arguments["job_id"] == 102:
                    raise ProcrastinateUniqueViolation("lock conflict", constraint_name=LOCK_CONSTRAINT)
                return [
                    {
                        "id": 103,
                        "queue_name": "default",
                        "task_name": scheduler_mod.TENANT_CONCURRENCY_LIMITED_TASKS[0],
                        "priority": 0,
                        "lock": "free-lock",
                        "queueing_lock": None,
                        "args": {"tenant_id": tenant_id},
                        "status": "doing",
                        "scheduled_at": None,
                        "attempts": 0,
                        "abort_requested": False,
                        "worker_id": arguments["worker_id"],
                    }
                ]
            raise AssertionError(f"Unexpected query: {query[:80]}")

    manager = scheduler_mod.TenantJobManager(connector=_FakeConnector())
    with caplog.at_level(logging.WARNING, logger=scheduler_mod.__name__):
        claimed = asyncio.run(manager.fetch_job(queues=["default"], worker_id=7))

    assert claimed is not None
    assert claimed.id == 103
    # 第二轮探查必须跳过 actual-conflict-lock，而不是陈旧的 stale-peek-lock
    assert len(captured_skip_locks) >= 2
    assert "actual-conflict-lock" in captured_skip_locks[1]
    assert "stale-peek-lock" not in captured_skip_locks[1]
    assert any("未找到对应租户或套餐配额记录" in rec.getMessage() for rec in caplog.records)


# ---------------------------------------------------------------------------
# BL-004 & BL-009B: ai_conclusion 绑定校验与多画布同名参数冲突
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("category", "title", "content"),
    [
        ("fact", "结论", "华东渠道销售额排名第一"),
        ("statistical_finding", "发现", "华东与华南存在显著分化"),
        (None, "结论", "一般性结论但未指定分类"),
        ("hypothesis", "假设", "预计 Q4 销售额增长 15%"),
        ("hypothesis", "华东营收预计上涨 20%", "整体趋势向好且渠道健康"),
        ("recommendation", "建议", "建议将单价控制在 22.5 元以内"),
        ("limitation", "口径限制", "当前仅覆盖百分之三十门店样本"),
    ],
)
def test_ai_conclusion_requires_canvas_binding_for_fact_finding_or_numeric_claims(
    category: p2d.AiConclusionCategory | None,
    title: str,
    content: str,
) -> None:
    """新建/更新报告时，事实/统计发现类、未分类或标题/正文含数值断言的未绑定 ai_conclusion 必须 Fail-Fast 拒绝；
    同时存量 blocks_json 经 ReportBlock.model_validate 回读不得 500，且渲染层隔离为 unverified。"""
    legacy_block = p2d.ReportBlock(
        block_id="b_ai",
        block_type="ai_conclusion",
        title=title,
        content=content,
        conclusion_category=category,
        canvas_id=None,
        node_id=None,
    )
    assert p2d.ai_conclusion_requires_binding(legacy_block) is True
    rendered_legacy = reports_service._render_unbound_ai_conclusion_block(legacy_block)
    assert rendered_legacy.status == "unverified"
    assert rendered_legacy.message is not None
    assert "人工手填未绑定计算依据" in rendered_legacy.message

    with pytest.raises(ValidationError):
        p2d.ReportCreate(title="含未绑定数值结论的报告", blocks=[legacy_block])
    with pytest.raises(ValidationError):
        p2d.ReportUpdate(version=1, blocks=[legacy_block])


def test_legacy_frozen_unbound_ai_conclusion_view_projection_isolates_without_mutating_raw() -> None:
    """历史静态快照中已落盘的未绑定 status='ok' ai_conclusion 经视图投影后必须隔离为 unverified，不冒充经验证。"""
    raw_legacy = p2d.RenderedReportBlock(
        block_id="b_old_ai",
        block_type="ai_conclusion",
        title="历史手填",
        status="ok",
        content="历史手填营收 888 万",
        conclusion_category="fact",
        canvas_id=None,
        node_id=None,
    )
    projected = p2d.normalize_rendered_ai_conclusion_for_view(raw_legacy)
    assert raw_legacy.status == "ok"  # 原对象/冻结原文不被篡改
    assert projected.status == "unverified"
    assert projected.message is not None
    assert "人工手填未绑定计算依据" in projected.message
    ev = projected.metric_definition.get("conclusion_evidence")
    assert isinstance(ev, dict)
    assert ev["authoring_mode"] == "manual_unbound"
    assert ev["verified_by_engine"] is False


def test_qualitative_hypothesis_without_numbers_allowed_as_unbound_manual_block() -> None:
    """不含数值断言的纯定性假设/建议/局限性允许不绑定，但必须由渲染层隔离标注为 unverified。"""
    block = p2d.ReportBlock(
        block_id="b_hyp",
        block_type="ai_conclusion",
        title="业务假设",
        content="华东渠道近期动销放缓可能与终端铺货节奏变化有关",
        conclusion_category="hypothesis",
        canvas_id=None,
        node_id=None,
    )
    assert p2d.ai_conclusion_requires_binding(block) is False
    rendered = reports_service._render_unbound_ai_conclusion_block(block)
    assert rendered.status == "unverified"
    assert rendered.message is not None
    assert "人工手填未绑定计算依据" in rendered.message
    assert rendered.metric_definition.get("conclusion_evidence", {}).get("authoring_mode") == "manual_unbound"


def test_report_runtime_parameter_conflict_detection_rejects_ambiguous_shared_override() -> None:
    """多画布对同名参数声明不同类型时，禁止通过顶层共享 parameter_values 传入该冲突参数。"""
    c1 = uuid4()
    c2 = uuid4()
    conflicts = reports_service._detect_parameter_kind_conflicts(
        {
            c1: ("画布一", [Parameter(name="threshold", kind="number")]),
            c2: ("画布二", [Parameter(name="threshold", kind="dimension")]),
        }
    )
    assert "threshold" in conflicts
    with pytest.raises(AppError) as exc_info:
        reports_service._assert_no_conflicting_runtime_parameters(
            runtime_values={"threshold": 100},
            conflicts=conflicts,
        )
    assert exc_info.value.code is ErrorCode.VALIDATION_FAILED
    assert "threshold" in exc_info.value.message


# ---------------------------------------------------------------------------
# BL-036: 心跳防误杀合法长任务、same_attempt_finalized 与派生清理告警
# ---------------------------------------------------------------------------


def test_stale_running_check_respects_recent_heartbeat_for_long_running_task() -> None:
    """已启动超 300s 但最近刚续约心跳的合法长任务不得被误判为僵死。"""
    now = datetime(2026, 12, 17, 10, 10, 0, tzinfo=UTC)
    active_long_run = AnalysisScheduleRun(
        id=uuid4(),
        schedule_id=uuid4(),
        idempotency_key="long-run-1",
        trigger_source="manual",
        status=AnalysisScheduleRunStatus.RUNNING.value,
        attempt_count=1,
        started_at=now - timedelta(seconds=600),
        created_at=now - timedelta(seconds=601),
        result_summary_json={"heartbeat_at": (now - timedelta(seconds=20)).isoformat()},
    )
    dead_run = AnalysisScheduleRun(
        id=uuid4(),
        schedule_id=uuid4(),
        idempotency_key="dead-run-1",
        trigger_source="manual",
        status=AnalysisScheduleRunStatus.RUNNING.value,
        attempt_count=1,
        started_at=now - timedelta(seconds=600),
        created_at=now - timedelta(seconds=601),
        result_summary_json={"heartbeat_at": (now - timedelta(seconds=360)).isoformat()},
    )
    assert schedules_service._is_stale_running_run(active_long_run, now=now, stale_running_timeout_seconds=300) is False
    assert schedules_service._is_stale_running_run(dead_run, now=now, stale_running_timeout_seconds=300) is True


@pytest.mark.parametrize(
    ("status", "delivered_at", "attempt_count", "claimed_attempt", "expected_same"),
    [
        (AnalysisScheduleRunStatus.PENDING_REVIEW.value, None, 1, 1, True),
        (AnalysisScheduleRunStatus.BLOCKED_REVOKED.value, None, 1, 1, True),
        (AnalysisScheduleRunStatus.SUCCEEDED.value, datetime(2026, 12, 17, tzinfo=UTC), 1, 1, True),
        (AnalysisScheduleRunStatus.FAILED.value, None, 1, 1, False),
        (AnalysisScheduleRunStatus.PENDING_REVIEW.value, None, 2, 1, False),
    ],
)
def test_is_same_attempt_finalized_distinguishes_holding_statuses_from_fenced_attempts(
    status: str,
    delivered_at: datetime | None,
    attempt_count: int,
    claimed_attempt: int,
    expected_same: bool,
) -> None:
    """同一尝试产生的 pending_review/blocked_revoked 不得误标 deduplicated=True。"""
    run_row = AnalysisScheduleRun(
        id=uuid4(),
        schedule_id=uuid4(),
        idempotency_key="k",
        trigger_source="manual",
        status=status,
        attempt_count=attempt_count,
        delivered_at=delivered_at,
        created_at=datetime(2026, 12, 17, tzinfo=UTC),
    )
    assert schedules_service._is_same_attempt_finalized(run_row, claimed_attempt=claimed_attempt) is expected_same


def test_derived_cleanup_uncommitted_file_logs_warning_instead_of_silencing_oserror(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """派生快照回滚清理物理文件遇到非 FileNotFoundError 的 OSError 时必须记录 warning 告警。"""
    fake_file = tmp_path / "orphan.parquet"
    fake_file.write_bytes(b"PAR1")
    with (
        patch.object(Path, "unlink", side_effect=PermissionError("read-only fs")),
        caplog.at_level(logging.WARNING, logger=derived_service.__name__),
    ):
        derived_service._cleanup_uncommitted_snapshot_file(
            fake_file,
            dataset_id=uuid4(),
            snapshot_id=uuid4(),
            storage_key="tenant/derived/orphan.parquet",
        )

    assert any("孤儿" in rec.getMessage() for rec in caplog.records)
