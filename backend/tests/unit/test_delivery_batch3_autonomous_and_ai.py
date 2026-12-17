"""第 3 批交付整改（#411：BL-006 / BL-007 / BL-010 / BL-035A / BL-035B / BL-035C）纯单测。

验证不依赖外部模型的纯计算/状态机/节流/白名单/契约不变量：
1. BL-035A：_stop_reason_for_status 精确区分 failed / conflict(running) / cancelled 等全部终态；
   runs.py checkpoint 仅在 0.4s 写节流或进度变更时轮询 AnalysisAutonomousTask.status，杜绝 80ms 空轮询；
2. BL-035C：「总额/合计/总计/峰值/排名」移出通用白名单仅限 add_summary 放行，
   add_anomaly_check / add_forecast 不得剥离这些词；schema 明确写明步骤指令聚合词优先级规则；
3. BL-010：AnalysisChatRequest 支持显式 work_mode（manual / collaborative），默认 collaborative 且拒绝非法值。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.guard import TenantContext
from app.db.tenant.analysis import AnalysisAutonomousStatus
from app.engine.analytics.sandbox import Limits
from app.modules.ai.schemas import AnalysisChatRequest
from app.modules.analysis import autonomous_service, runs
from app.modules.analysis import phase3_autonomous_schemas as p3


def test_bl035a_stop_reason_distinguishes_failed_conflict_and_cancelled() -> None:
    assert autonomous_service._stop_reason_for_status(AnalysisAutonomousStatus.COMPLETED.value) == "completed"
    assert autonomous_service._stop_reason_for_status(AnalysisAutonomousStatus.PAUSED.value) == "paused"
    assert autonomous_service._stop_reason_for_status(AnalysisAutonomousStatus.STOPPED.value) == "stopped"
    assert (
        autonomous_service._stop_reason_for_status(AnalysisAutonomousStatus.BUDGET_EXHAUSTED.value)
        == "budget_exhausted"
    )
    assert autonomous_service._stop_reason_for_status(AnalysisAutonomousStatus.FAILED.value) == "failed"
    assert autonomous_service._stop_reason_for_status(AnalysisAutonomousStatus.RUNNING.value) == "conflict"
    assert autonomous_service._stop_reason_for_status("unknown_cancelled") == "cancelled"


def test_bl035a_runs_checkpoint_throttles_autonomous_task_status_polling_to_write_interval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """80ms 节拍间仅查 AnalysisRun.cancel_requested，不每 80ms 重复查 AnalysisAutonomousTask.status。"""
    clock_now = [100.0]
    monkeypatch.setattr(runs, "monotonic", lambda: clock_now[0])

    executed_sql: list[str] = []

    class _FakeDb:
        async def scalar(self, stmt: object) -> object:
            sql_text = str(stmt)
            executed_sql.append(sql_text)
            if "analysis_autonomous_tasks" in sql_text:
                return AnalysisAutonomousStatus.RUNNING.value
            return False

        async def execute(self, stmt: object) -> None:
            executed_sql.append(str(stmt))

        async def commit(self) -> None:
            return None

        async def rollback(self) -> None:
            return None

    fake_ctx = SimpleNamespace(
        account_id=uuid4(),
        employee_id=uuid4(),
        require_human_account_id=lambda _msg="": uuid4(),
    )
    tracker = runs.RunTracker(
        ctx=cast(TenantContext, fake_ctx),
        db=cast(AsyncSession, _FakeDb()),
        identifier=uuid4(),
        limits=cast(Limits, SimpleNamespace()),
        canvas=None,
        candidate=False,
        platform=cast(AsyncSession, AsyncMock()),
        autonomous_task_id=uuid4(),
    )

    async def _run() -> None:
        # t = 100.00（首次写入）：允许检查一次任务状态
        await tracker.checkpoint()
        # 连续 4 次 80ms 节拍（100.08, 100.16, 100.24, 100.32）未满 0.4s：不得查询 analysis_autonomous_tasks
        for delta in (0.08, 0.16, 0.24, 0.32):
            clock_now[0] = 100.0 + delta
            await tracker.checkpoint()
        # t = 100.45（超过 0.4s 写节流）：再次检查一次任务状态
        clock_now[0] = 100.45
        await tracker.checkpoint()

    asyncio.run(_run())
    task_queries = [s for s in executed_sql if "analysis_autonomous_tasks" in s]
    assert len(task_queries) == 2, f"期望仅在 0.4s 节流窗口内查询 2 次任务状态，实际 {len(task_queries)} 次"


def test_bl035c_anomaly_whitelist_rejects_summary_only_terms_and_schema_documents_precedence() -> None:
    """「总额/合计/总计/峰值/排名」仅限 add_summary 放行，异常检测与趋势预测必须保留为未匹配词触发澄清。"""
    for term in ("总额", "合计", "总计", "峰值", "排名"):
        unmatched_anom = autonomous_service._extract_unmatched_chinese_terms(
            f"{term}有没有异常",
            action_kind="add_anomaly_check",
            known_columns=["region", "revenue_avg"],
            ignored_phrases=[],
            already_unknown=[],
        )
        assert term in unmatched_anom, f"add_anomaly_check 不得静默剥离「{term}」"

        unmatched_fcst = autonomous_service._extract_unmatched_chinese_terms(
            f"预测未来3期{term}走势",
            action_kind="add_forecast",
            known_columns=["month", "revenue_avg"],
            ignored_phrases=[],
            already_unknown=[],
        )
        assert term in unmatched_fcst, f"add_forecast 不得静默剥离「{term}」"

        unmatched_sum = autonomous_service._extract_unmatched_chinese_terms(
            f"按 region 统计 revenue {term}",
            action_kind="add_summary",
            known_columns=["region", "revenue"],
            ignored_phrases=[],
            already_unknown=[],
        )
        assert unmatched_sum == [], f"add_summary 合法显式列名配合「{term}」应放行"

    step_desc = p3.StepAutonomousTaskRequest.model_fields["instruction"].description or ""
    stream_desc = p3.StreamAutonomousTaskRequest.model_fields["instruction"].description or ""
    assert "优先" in step_desc
    assert "goal" in step_desc
    assert "点名字段" in step_desc or "指定字段" in step_desc
    assert "优先" in stream_desc
    assert "goal" in stream_desc


def test_bl010_analysis_chat_request_supports_explicit_work_mode() -> None:
    default_req = AnalysisChatRequest(question="有哪些可用字段")
    assert default_req.work_mode == "collaborative"

    manual_req = AnalysisChatRequest(question="按部门统计人数", work_mode="manual")
    assert manual_req.work_mode == "manual"

    with pytest.raises(ValidationError):
        AnalysisChatRequest.model_validate({"question": "测试", "work_mode": "autonomous"})


def test_bl035a_runs_checkpoint_still_cancels_when_task_paused_at_throttle_tick(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock_now = [200.0]
    monkeypatch.setattr(runs, "monotonic", lambda: clock_now[0])

    mark_cancelled_calls = 0

    class _PausedDb:
        async def scalar(self, stmt: object) -> object:
            sql_text = str(stmt)
            if "analysis_autonomous_tasks" in sql_text:
                return AnalysisAutonomousStatus.PAUSED.value
            return False

        async def execute(self, stmt: object) -> None:
            nonlocal mark_cancelled_calls
            if "analysis_runs" in str(stmt):
                mark_cancelled_calls += 1

        commit = AsyncMock(return_value=None)
        rollback = AsyncMock(return_value=None)

    fake_ctx = SimpleNamespace(
        account_id=uuid4(),
        employee_id=uuid4(),
        require_human_account_id=lambda _msg="": uuid4(),
    )
    tracker = runs.RunTracker(
        ctx=cast(TenantContext, fake_ctx),
        db=cast(AsyncSession, _PausedDb()),
        identifier=uuid4(),
        limits=cast(Limits, SimpleNamespace()),
        canvas=None,
        candidate=False,
        platform=cast(AsyncSession, AsyncMock()),
        autonomous_task_id=uuid4(),
    )
    with pytest.raises(runs.Cancelled):
        asyncio.run(tracker.checkpoint())
    assert mark_cancelled_calls == 1
