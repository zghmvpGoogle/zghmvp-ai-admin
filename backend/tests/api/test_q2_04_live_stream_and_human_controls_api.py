"""Q2-04（#379）TDD 验收测试：画布实时流式推进自主探索与人工暂停/恢复/终止/撤销控制。

严格使用真实 PG18 + FastAPI TestClient + 独立隔离分析进程 + `app.state.ai_inner_model_builder` 注入
`FunctionModel`，全程零真实外部 LLM 调用、零业务库触碰：
1. 流式多步推进（`POST /api/v1/tenant/analysis/autonomous/tasks/{id}/stream`，NDJSON）按序输出
   `task_snapshot` -> `step_started` -> `step_completed` -> `done`，工作副本逐帧演进，正式画布零改动；
2. 反例 1（暂停/终止立即阻断后续模型调用并取消在途隔离计算任务；`paused` / `stopped` / `budget_exhausted`
   任务拒绝继续流式推进）；
3. 反例 2（预览/撤销期间正式画布零改动；画布并发升版后 `apply-draft` 与 `stream` 均返回 409 版本冲突）；
4. 反例 3（非项目成员 404、非任务发起人 403、流式推进中途撤权立即拦截并停止下一步模型请求）。
"""

from __future__ import annotations

import asyncio
import base64
import json
import threading
import time
from collections.abc import Callable
from typing import Any
from unittest.mock import patch
from uuid import UUID

from fastapi.testclient import TestClient
from pydantic_ai.messages import ModelMessage
from pydantic_ai.models.function import AgentInfo
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.gateway import InnerModelBuilder
from app.auth import TenantContext
from app.auth.guard import UtcClock
from app.auth.permissions import (
    AI_ASSISTANT_USE,
    ANALYSIS_CANVAS_EXECUTE,
    ANALYSIS_CANVAS_MANAGE,
    ANALYSIS_CANVAS_READ,
    ANALYSIS_DATASET_READ,
)
from app.core.ai_deps import get_ai_inner_model_builder
from app.core.errors import AppError, ErrorCode
from app.core.secret_box import SecretBox, generate_encryption_key
from app.core.settings import Settings
from app.db.tenant.analysis import DatasetModelAccessLevel
from app.engine.analytics.isolated_plan import Progress
from app.engine.analytics.isolation import Job
from app.main import create_app
from app.modules.analysis import autonomous_service as auto_svc
from app.modules.analysis import phase3_autonomous_schemas as p3_auto
from app.modules.analysis import runs as analysis_runs
from app.tenancy import TenantEnginePool, dispose_all_tenant_engines
from tests.ai_overrides import set_ai_override
from tests.api.test_ai_chat_confirmations_and_retention_api import _seed_ai_chat_route
from tests.api.test_analysis_chat import set_tenant_model_tier_grants
from tests.api.test_q2_01_autonomous_model_decision_api import _headers, _login_tenant
from tests.api.test_q2_03_dynamic_branch_from_intermediate_results_api import (
    _build_regional_price_csv,
    _extract_autonomous_ctx_and_assert_clean_egress,
    _make_function_model,
    _make_test_settings,
    _tenant_db_url,
)
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import build_golden_sample, cleanup_golden_sample
from tests.unit.test_phase3_extended_connectors_and_autonomous import _grant_tenant_role


def _parse_ndjson(raw_text: str) -> list[dict[str, Any]]:
    lines = [line.strip() for line in raw_text.splitlines() if line.strip()]
    return [json.loads(line) for line in lines]


def _setup_project_dataset_canvas(
    client: TestClient,
    *,
    admin_hdr: dict[str, str],
    admin_emp_id: str,
    member_emp_ids: list[str],
    member_role: str = "analyst",
    drop_region: str = "华东",
) -> tuple[str, str, str]:
    proj_id = str(
        client.post(
            "/api/v1/tenant/analysis/projects",
            headers=admin_hdr,
            json={
                "name": "Q2-04 实时流式探索项目",
                "members": [
                    {"grantee_type": "employee", "grantee_id": eid, "role": member_role} for eid in member_emp_ids
                ],
            },
        ).json()["id"]
    )
    ds_r = client.post(
        "/api/v1/tenant/analysis/datasets/file",
        headers=admin_hdr,
        json={
            "name": "Q2-04 区域采价表",
            "project_id": proj_id,
            "original_filename": "q204.csv",
            "batch_label": "首批",
            "xlsx": base64.b64encode(_build_regional_price_csv(drop_region=drop_region).encode()).decode("ascii"),
            "sheet": "CSV",
            "file_format": "csv",
            "selected_columns": [
                {"index": 1, "name": "region", "kind": "dimension"},
                {"index": 2, "name": "period", "kind": "dimension"},
                {"index": 3, "name": "store_id", "kind": "dimension"},
                {"index": 4, "name": "price", "kind": "measure"},
            ],
        },
    )
    assert ds_r.status_code == 200, ds_r.text
    ds_id = str(ds_r.json()["id"])

    pol_r = client.put(
        f"/api/v1/tenant/analysis/datasets/{ds_id}/policies",
        headers=admin_hdr,
        json={
            "version": int(ds_r.json()["version"]),
            "policies": [
                {
                    "project_id": proj_id,
                    "grantee_type": "employee",
                    "grantee_id": admin_emp_id,
                    "effect": "allow",
                    "row_scope_mode": "all_rows",
                    "allowed_operations": ["read", "run", "edit"],
                    "model_access_level": "summary",
                },
                *[
                    {
                        "project_id": proj_id,
                        "grantee_type": "employee",
                        "grantee_id": eid,
                        "effect": "allow",
                        "row_scope_mode": "all_rows",
                        "allowed_operations": ["read", "run", "edit"],
                        "model_access_level": "summary",
                    }
                    for eid in member_emp_ids
                ],
            ],
        },
    )
    assert pol_r.status_code == 200, pol_r.text

    cv_r = client.post(
        "/api/v1/tenant/analysis/canvases",
        headers=admin_hdr,
        json={
            "name": "Q2-04 实时预览画布",
            "project_id": proj_id,
            "definition": {
                "schema_version": 2,
                "nodes": [
                    {
                        "id": "src",
                        "type": "dataset",
                        "config_version": 1,
                        "config": {"dataset_id": ds_id},
                    }
                ],
                "edges": [],
            },
        },
    )
    assert cv_r.status_code == 200, cv_r.text
    return proj_id, ds_id, str(cv_r.json()["id"])


def test_q2_04_stream_multi_step_live_frames_and_canvas_isolation(platform_admin_url: str) -> None:
    """核心路径 + 反例 2：NDJSON 流式多步推进实时输出节点演进帧，正式画布零改动，撤销与并发升版门禁生效。"""
    enc_key = generate_encryption_key()
    with temporary_platform_database(platform_admin_url) as (_db_name, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        try:
            tenant_a = sample.tenants["A"]
            member = sample.accounts["李华"]
            member_emp_uuid = member.employee_ids_by_tenant["A"]
            t_db_url = asyncio.run(_tenant_db_url(p_url, tenant_a.tenant_id))
            _grant_tenant_role(
                t_db_url,
                employee_id=member_emp_uuid,
                department_id=tenant_a.departments["sales_1"],
                permission_codes=[
                    AI_ASSISTANT_USE,
                    ANALYSIS_DATASET_READ,
                    ANALYSIS_CANVAS_READ,
                    ANALYSIS_CANVAS_EXECUTE,
                    ANALYSIS_CANVAS_MANAGE,
                ],
            )
            settings = _make_test_settings(p_url, enc_key)
            app = create_app(settings=settings)
            with TestClient(app, base_url="https://testserver") as client:
                admin_hdr = _headers(
                    _login_tenant(client, username=tenant_a.initial_admin_username, tenant_id=tenant_a.tenant_id)
                )
                admin_emp_id = str(
                    client.get("/api/v1/session/me", headers=admin_hdr).json()["employee"]["employee_id"]
                )
                member_hdr = _headers(_login_tenant(client, username=member.username, tenant_id=tenant_a.tenant_id))
                member_emp_id = str(member_emp_uuid)

                model_id = asyncio.run(_seed_ai_chat_route(p_url, enc_key=enc_key))
                set_tenant_model_tier_grants(client, admin_hdr, {model_id: "summary"})
                proj_id, ds_id, cv_id = _setup_project_dataset_canvas(
                    client,
                    admin_hdr=admin_hdr,
                    admin_emp_id=admin_emp_id,
                    member_emp_ids=[member_emp_id],
                    member_role="owner",
                    drop_region="华东",
                )

                def _three_step_decide(messages: list[ModelMessage], info: AgentInfo) -> dict[str, Any]:
                    ctx_obj = _extract_autonomous_ctx_and_assert_clean_egress(messages, info)
                    src = ctx_obj["sources"][0]
                    dims = [c for c, r in src["columns"].items() if r == "dimension"]
                    meas = next(c for c, r in src["columns"].items() if r == "measure")
                    completed = ctx_obj.get("completed_steps") or []
                    if len(completed) == 0:
                        return {
                            "action_kind": "add_summary",
                            "source_node": src["root"],
                            "group_by": [dims[0]],
                            "measure_columns": [meas],
                            "agg_op": "avg",
                            "rationale": f"第 1 步：按 {dims[0]} 汇总 {meas} 均价。",
                        }
                    if len(completed) == 1:
                        ev = ctx_obj["execution_evidence"][0]
                        lowest = min(ev["groups"], key=lambda g: next(iter(g["metrics"].values())))
                        low_v = lowest["key_values"][dims[0]]
                        return {
                            "action_kind": "add_filter",
                            "source_node": src["root"],
                            "filter_column": dims[0],
                            "filter_op": "eq",
                            "filter_value_code": low_v,
                            "rationale": f"第 2 步：聚焦价格下降区域 {low_v} 建立筛选分支。",
                        }
                    return {
                        "action_kind": "complete",
                        "rationale": "第 3 步：已完成分组汇总与异常区域定位，结束探索。",
                    }

                set_ai_override(
                    app, get_ai_inner_model_builder, lambda _t, _to: (_make_function_model(_three_step_decide), None)
                )

                start_r = client.post(
                    "/api/v1/tenant/analysis/autonomous/tasks",
                    headers=member_hdr,
                    json={"canvas_id": cv_id, "goal": "按 region 分析 price 均价并定位下降区域", "max_steps": 5},
                )
                assert start_r.status_code == 200, start_r.text
                tid = str(start_r.json()["id"])

                stream_r = client.post(
                    f"/api/v1/tenant/analysis/autonomous/tasks/{tid}/stream",
                    headers={**member_hdr, "Accept": "application/x-ndjson"},
                    json={},
                )
                assert stream_r.status_code == 200, stream_r.text
                assert "application/x-ndjson" in stream_r.headers.get("content-type", "")
                assert stream_r.headers.get("x-accel-buffering") == "no"
                assert "no-store" in stream_r.headers.get("cache-control", "")

                frames = _parse_ndjson(stream_r.text)
                frame_types = [f["type"] for f in frames]
                assert frame_types == [
                    "task_snapshot",
                    "step_started",
                    "step_completed",
                    "step_started",
                    "step_completed",
                    "step_started",
                    "step_completed",
                    "done",
                ], frame_types

                # 校验每帧工作副本节点数渐进增长且真实 Token 累加
                completed_frames = [f for f in frames if f["type"] == "step_completed"]
                assert [len(f["task"]["working_plan_json"]["nodes"]) for f in completed_frames] == [2, 3, 3]
                assert [f["step"]["step_no"] for f in completed_frames] == [1, 2, 3]
                assert completed_frames[0]["step"]["nodes_executed"] is True
                assert completed_frames[1]["step"]["nodes_executed"] is True
                assert frames[-1]["stop_reason"] == "completed"
                assert frames[-1]["task"]["status"] == "completed"
                assert frames[-1]["task"]["used_steps"] == 3
                tokens_after_stream = int(frames[-1]["task"]["used_tokens"])
                assert tokens_after_stream > 0

                # 反例 2：流式执行与预览期间正式画布版本与节点定义零改动
                official_before = client.get(f"/api/v1/tenant/analysis/canvases/{cv_id}", headers=member_hdr)
                assert official_before.status_code == 200
                assert int(official_before.json()["version"]) == 1
                assert len(official_before.json()["definition"]["nodes"]) == 1

                # 确定性撤销最近两步（Step 3 complete -> Step 2 filter），工作副本节点数回到 2 且预算不退还
                u1 = client.post(f"/api/v1/tenant/analysis/autonomous/tasks/{tid}/undo", headers=member_hdr)
                assert u1.status_code == 200, u1.text
                u2 = client.post(f"/api/v1/tenant/analysis/autonomous/tasks/{tid}/undo", headers=member_hdr)
                assert u2.status_code == 200, u2.text
                assert len(u2.json()["working_plan_json"]["nodes"]) == 2
                assert int(u2.json()["used_steps"]) == 3
                assert int(u2.json()["used_tokens"]) == tokens_after_stream

                # 应用到个人草稿，正式画布仍保持 v1 零改动
                apply_r = client.post(
                    f"/api/v1/tenant/analysis/autonomous/tasks/{tid}/apply-draft",
                    headers=member_hdr,
                    json={"expected_canvas_version": 1, "force_overwrite_draft": False},
                )
                assert apply_r.status_code == 200, apply_r.text
                official_after_draft = client.get(f"/api/v1/tenant/analysis/canvases/{cv_id}", headers=member_hdr)
                assert int(official_after_draft.json()["version"]) == 1
                assert len(official_after_draft.json()["definition"]["nodes"]) == 1

                # 正式画布并发升版为 v2 后，旧任务 apply-draft 必须以 409 autonomous_canvas_version_stale 拒绝覆盖
                up_r = client.post(
                    "/api/v1/tenant/analysis/canvases",
                    headers=admin_hdr,
                    json={
                        "id": cv_id,
                        "version": 1,
                        "name": "Q2-04 实时预览画布-v2",
                        "project_id": proj_id,
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "src",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": ds_id},
                                }
                            ],
                            "edges": [],
                        },
                    },
                )
                assert up_r.status_code == 200, up_r.text
                stale_apply = client.post(
                    f"/api/v1/tenant/analysis/autonomous/tasks/{tid}/apply-draft",
                    headers=member_hdr,
                    json={"force_overwrite_draft": True},
                )
                assert stale_apply.status_code == 409, stale_apply.text
                assert stale_apply.json()["detail"]["reason"] == "autonomous_canvas_version_stale"
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_q2_04_counterexample1_pause_stop_halts_stream_and_cancels_inflight_run(platform_admin_url: str) -> None:
    """反例 1：暂停/终止后严禁再发模型请求或新增步骤；暂停/终止取消在途隔离计算；非 running 任务拒绝对话流推进。"""
    enc_key = generate_encryption_key()
    with temporary_platform_database(platform_admin_url) as (_db_name, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        try:
            tenant_a = sample.tenants["A"]
            member = sample.accounts["李华"]
            member_emp_uuid = member.employee_ids_by_tenant["A"]
            t_db_url = asyncio.run(_tenant_db_url(p_url, tenant_a.tenant_id))
            _grant_tenant_role(
                t_db_url,
                employee_id=member_emp_uuid,
                department_id=tenant_a.departments["sales_1"],
                permission_codes=[
                    AI_ASSISTANT_USE,
                    ANALYSIS_DATASET_READ,
                    ANALYSIS_CANVAS_READ,
                    ANALYSIS_CANVAS_EXECUTE,
                ],
            )
            settings = _make_test_settings(p_url, enc_key)
            app = create_app(settings=settings)
            with TestClient(app, base_url="https://testserver") as client:
                admin_hdr = _headers(
                    _login_tenant(client, username=tenant_a.initial_admin_username, tenant_id=tenant_a.tenant_id)
                )
                admin_emp_id = str(
                    client.get("/api/v1/session/me", headers=admin_hdr).json()["employee"]["employee_id"]
                )
                member_hdr = _headers(_login_tenant(client, username=member.username, tenant_id=tenant_a.tenant_id))
                member_emp_id = str(member_emp_uuid)

                model_id = asyncio.run(_seed_ai_chat_route(p_url, enc_key=enc_key))
                set_tenant_model_tier_grants(client, admin_hdr, {model_id: "summary"})
                _, _, cv_id = _setup_project_dataset_canvas(
                    client,
                    admin_hdr=admin_hdr,
                    admin_emp_id=admin_emp_id,
                    member_emp_ids=[member_emp_id],
                )

                # 1A：任务推进第 1 步后，在进入第 2 步前人工点击暂停 -> 流必须立刻收尾，绝不发出第 2 次模型请求
                tid = str(
                    client.post(
                        "/api/v1/tenant/analysis/autonomous/tasks",
                        headers=member_hdr,
                        json={"canvas_id": cv_id, "goal": "按 region 分析 price 均价", "max_steps": 4},
                    ).json()["id"]
                )
                model_calls = 0

                def _decide_step_then_pause(messages: list[ModelMessage], info: AgentInfo) -> dict[str, Any]:
                    nonlocal model_calls
                    model_calls += 1
                    ctx_obj = _extract_autonomous_ctx_and_assert_clean_egress(messages, info)
                    src = ctx_obj["sources"][0]
                    dims = [c for c, r in src["columns"].items() if r == "dimension"]
                    meas = next(c for c, r in src["columns"].items() if r == "measure")
                    return {
                        "action_kind": "add_summary",
                        "source_node": src["root"],
                        "group_by": [dims[0]],
                        "measure_columns": [meas],
                        "agg_op": "avg",
                        "rationale": f"按 {dims[0]} 计算 {meas} 均价。",
                    }

                set_ai_override(
                    app,
                    get_ai_inner_model_builder,
                    lambda _t, _to: (_make_function_model(_decide_step_then_pause), None),
                )

                # 通过在流式仅跑 1 步暂停，再验证 paused 任务直接被拒
                s1 = client.post(
                    f"/api/v1/tenant/analysis/autonomous/tasks/{tid}/stream",
                    headers={**member_hdr, "Accept": "application/x-ndjson"},
                    json={"max_steps_in_stream": 1},
                )
                assert s1.status_code == 200, s1.text
                f1 = _parse_ndjson(s1.text)
                assert f1[-1]["type"] == "done"
                assert f1[-1]["stop_reason"] == "stream_step_limit"
                assert model_calls == 1

                # 暂停任务后尝试继续流式推进 -> 必须 409 拒绝且零新增模型请求
                p_r = client.post(f"/api/v1/tenant/analysis/autonomous/tasks/{tid}/pause", headers=member_hdr)
                assert p_r.status_code == 200, p_r.text
                assert p_r.json()["status"] == "paused"

                refused_paused = client.post(
                    f"/api/v1/tenant/analysis/autonomous/tasks/{tid}/stream",
                    headers={**member_hdr, "Accept": "application/x-ndjson"},
                    json={},
                )
                assert refused_paused.status_code == 409, refused_paused.text
                assert refused_paused.json()["detail"]["reason"] == "invalid_task_state"
                assert model_calls == 1

                # 1B：恢复任务后开启流式多步推进，在隔离计算子进程执行中并发触发 /stop
                # -> 必须取消在途隔离计算任务（job.cancel() 被调用）、绝不落盘第 2 步、绝不再发起新模型调用
                r_res = client.post(f"/api/v1/tenant/analysis/autonomous/tasks/{tid}/resume", headers=member_hdr)
                assert r_res.status_code == 200, r_res.text
                assert r_res.json()["status"] == "running"

                entered_supervise = threading.Event()
                job_cancelled_flag = threading.Event()
                orig_supervise = analysis_runs.RunTracker.supervise

                async def _intercept_supervise[T](
                    self_tracker: analysis_runs.RunTracker,
                    job: Job,
                    work: Callable[[Progress], T],
                ) -> T:
                    orig_cancel = job.cancel

                    def _tracked_cancel() -> None:
                        job_cancelled_flag.set()
                        orig_cancel()

                    job.cancel = _tracked_cancel  # type: ignore[method-assign]

                    def _slow_work(progress_cb: Progress) -> T:
                        entered_supervise.set()
                        deadline = time.monotonic() + 8.0
                        while not job_cancelled_flag.is_set() and time.monotonic() < deadline:
                            time.sleep(0.05)
                        return work(progress_cb)

                    return await orig_supervise(self_tracker, job, _slow_work)

                stop_result: dict[str, Any] = {}

                def _concurrent_stop() -> None:
                    assert entered_supervise.wait(timeout=10.0), "未进入隔离计算 supervise 阶段"
                    resp = client.post(f"/api/v1/tenant/analysis/autonomous/tasks/{tid}/stop", headers=member_hdr)
                    stop_result["status_code"] = resp.status_code
                    stop_result["body"] = resp.json()

                stopper = threading.Thread(target=_concurrent_stop, daemon=True)
                stopper.start()
                with patch.object(analysis_runs.RunTracker, "supervise", _intercept_supervise):
                    s2 = client.post(
                        f"/api/v1/tenant/analysis/autonomous/tasks/{tid}/stream",
                        headers={**member_hdr, "Accept": "application/x-ndjson"},
                        json={},
                    )
                stopper.join(timeout=10.0)
                assert stop_result.get("status_code") == 200, stop_result
                assert job_cancelled_flag.is_set(), "终止任务后必须在途取消隔离计算任务（job.cancel 未触发）"
                assert s2.status_code == 200, s2.text
                f2 = _parse_ndjson(s2.text)
                assert f2[-1]["type"] == "done"
                assert f2[-1]["stop_reason"] == "stopped"
                assert f2[-1]["task"]["status"] == "stopped"
                # 第 2 步因中途被终止不得落盘，used_steps 保持 1，且模型只被调了第 2 步这 1 次，绝无第 3 次调用
                assert f2[-1]["task"]["used_steps"] == 1
                assert model_calls == 2

                # 1C：已终止（stopped）任务拒绝流式推进，0 次新模型调用
                refused_stopped = client.post(
                    f"/api/v1/tenant/analysis/autonomous/tasks/{tid}/stream",
                    headers={**member_hdr, "Accept": "application/x-ndjson"},
                    json={},
                )
                assert refused_stopped.status_code == 409, refused_stopped.text
                assert model_calls == 2

                # 1D：预算耗尽（budget_exhausted）任务拒绝流式推进，0 次新模型调用
                t_b = str(
                    client.post(
                        "/api/v1/tenant/analysis/autonomous/tasks",
                        headers=member_hdr,
                        json={
                            "canvas_id": cv_id,
                            "goal": "按 region 分析 price 均价",
                            "max_steps": 1,
                            "token_budget": 1000,
                        },
                    ).json()["id"]
                )
                sb = client.post(
                    f"/api/v1/tenant/analysis/autonomous/tasks/{t_b}/stream",
                    headers={**member_hdr, "Accept": "application/x-ndjson"},
                    json={},
                )
                assert sb.status_code == 200, sb.text
                fb = _parse_ndjson(sb.text)
                assert fb[-1]["type"] == "done"
                assert fb[-1]["task"]["status"] == "budget_exhausted"
                calls_before_exhausted = model_calls
                refused_exhausted = client.post(
                    f"/api/v1/tenant/analysis/autonomous/tasks/{t_b}/stream",
                    headers={**member_hdr, "Accept": "application/x-ndjson"},
                    json={},
                )
                assert refused_exhausted.status_code == 409, refused_exhausted.text
                assert model_calls == calls_before_exhausted
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_q2_04_counterexample3_unauthorized_and_revoked_controls_rejected(platform_admin_url: str) -> None:
    """反例 3：非项目成员 404、非任务发起人 403、流中途撤权立即拦截并停止后续模型请求。"""
    enc_key = generate_encryption_key()
    with temporary_platform_database(platform_admin_url) as (_db_name, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        try:
            tenant_a = sample.tenants["A"]
            owner = sample.accounts["李华"]
            peer = sample.accounts["王芳"]
            outsider = sample.accounts["赵磊"]
            t_db_url = asyncio.run(_tenant_db_url(p_url, tenant_a.tenant_id))
            for acc in (owner, peer, outsider):
                _grant_tenant_role(
                    t_db_url,
                    employee_id=acc.employee_ids_by_tenant["A"],
                    department_id=tenant_a.departments["sales_1"],
                    permission_codes=[
                        AI_ASSISTANT_USE,
                        ANALYSIS_DATASET_READ,
                        ANALYSIS_CANVAS_READ,
                        ANALYSIS_CANVAS_EXECUTE,
                    ],
                )
            settings = _make_test_settings(p_url, enc_key)
            app = create_app(settings=settings)
            with TestClient(app, base_url="https://testserver") as client:
                admin_hdr = _headers(
                    _login_tenant(client, username=tenant_a.initial_admin_username, tenant_id=tenant_a.tenant_id)
                )
                admin_emp_id = str(
                    client.get("/api/v1/session/me", headers=admin_hdr).json()["employee"]["employee_id"]
                )
                owner_hdr = _headers(_login_tenant(client, username=owner.username, tenant_id=tenant_a.tenant_id))
                peer_hdr = _headers(_login_tenant(client, username=peer.username, tenant_id=tenant_a.tenant_id))
                outsider_hdr = _headers(_login_tenant(client, username=outsider.username, tenant_id=tenant_a.tenant_id))

                model_id = asyncio.run(_seed_ai_chat_route(p_url, enc_key=enc_key))
                set_tenant_model_tier_grants(client, admin_hdr, {model_id: "summary"})
                proj_id, _, cv_id = _setup_project_dataset_canvas(
                    client,
                    admin_hdr=admin_hdr,
                    admin_emp_id=admin_emp_id,
                    member_emp_ids=[
                        str(owner.employee_ids_by_tenant["A"]),
                        str(peer.employee_ids_by_tenant["A"]),
                    ],
                )

                tid = str(
                    client.post(
                        "/api/v1/tenant/analysis/autonomous/tasks",
                        headers=owner_hdr,
                        json={"canvas_id": cv_id, "goal": "按 region 分析 price 均价", "max_steps": 3},
                    ).json()["id"]
                )

                # 非项目成员调用流式推进与控制端点全部返回 404
                for ep, body in [
                    (f"/api/v1/tenant/analysis/autonomous/tasks/{tid}/stream", {}),
                    (f"/api/v1/tenant/analysis/autonomous/tasks/{tid}/pause", None),
                    (f"/api/v1/tenant/analysis/autonomous/tasks/{tid}/stop", None),
                    (f"/api/v1/tenant/analysis/autonomous/tasks/{tid}/undo", None),
                ]:
                    resp = (
                        client.post(ep, headers=outsider_hdr, json=body)
                        if body is not None
                        else client.post(ep, headers=outsider_hdr)
                    )
                    assert resp.status_code == 404, f"{ep} -> {resp.status_code}: {resp.text}"

                # 同项目非发起人调用流式推进与控制端点全部返回 403
                for ep, body in [
                    (f"/api/v1/tenant/analysis/autonomous/tasks/{tid}/stream", {}),
                    (f"/api/v1/tenant/analysis/autonomous/tasks/{tid}/pause", None),
                    (f"/api/v1/tenant/analysis/autonomous/tasks/{tid}/stop", None),
                    (f"/api/v1/tenant/analysis/autonomous/tasks/{tid}/undo", None),
                ]:
                    resp = (
                        client.post(ep, headers=peer_hdr, json=body)
                        if body is not None
                        else client.post(ep, headers=peer_hdr)
                    )
                    assert resp.status_code == 403, f"{ep} -> {resp.status_code}: {resp.text}"

                # 流式推进第 1 步完成后管理员将发起人移出项目 -> 第 2 步开始前立即拦截，发 error 帧且零第 2 次模型请求
                revoked_model_calls = 0

                def _decide_and_revoke_after_step1(messages: list[ModelMessage], info: AgentInfo) -> dict[str, Any]:
                    nonlocal revoked_model_calls
                    revoked_model_calls += 1
                    ctx_obj = _extract_autonomous_ctx_and_assert_clean_egress(messages, info)
                    src = ctx_obj["sources"][0]
                    dims = [c for c, r in src["columns"].items() if r == "dimension"]
                    meas = next(c for c, r in src["columns"].items() if r == "measure")
                    return {
                        "action_kind": "add_summary",
                        "source_node": src["root"],
                        "group_by": [dims[0]],
                        "measure_columns": [meas],
                        "agg_op": "avg",
                        "rationale": f"按 {dims[0]} 算 {meas} 均价。",
                    }

                set_ai_override(
                    app,
                    get_ai_inner_model_builder,
                    lambda _t, _to: (
                        _make_function_model(_decide_and_revoke_after_step1),
                        None,
                    ),
                )

                # 同一条多步流中途撤权：第 1 步模型刚落盘、流进入第 2 步前管理员将发起人移出项目
                # -> 流必须立即发出 error(404, task=None) 并停止，绝不发起第 2 次模型调用
                orig_step_fn = auto_svc.step_autonomous_task
                revoked_in_stream = False

                def _revoke_owner_from_project() -> None:
                    proj_get_inner = client.get(f"/api/v1/tenant/analysis/projects/{proj_id}", headers=admin_hdr)
                    assert proj_get_inner.status_code == 200, proj_get_inner.text
                    rm_inner = client.put(
                        f"/api/v1/tenant/analysis/projects/{proj_id}/members",
                        headers=admin_hdr,
                        json={
                            "version": int(proj_get_inner.json()["version"]),
                            "members": [
                                {
                                    "grantee_type": "employee",
                                    "grantee_id": str(peer.employee_ids_by_tenant["A"]),
                                    "role": "analyst",
                                }
                            ],
                        },
                    )
                    assert rm_inner.status_code == 200, rm_inner.text

                async def _step_then_revoke(
                    ctx: TenantContext,
                    db: AsyncSession,
                    platform: AsyncSession,
                    task_id: UUID,
                    payload: p3_auto.StepAutonomousTaskRequest | None,
                    clock: UtcClock,
                    *,
                    platform_session_factory: async_sessionmaker[AsyncSession],
                    settings: Settings,
                    secret_box: SecretBox,
                    engine_pool: TenantEnginePool | None = None,
                    inner_model_builder: InnerModelBuilder | None = None,
                    active_stream_id: UUID | None = None,
                ) -> p3_auto.AutonomousTaskItem:
                    nonlocal revoked_in_stream
                    res = await orig_step_fn(
                        ctx,
                        db,
                        platform,
                        task_id,
                        payload,
                        clock,
                        platform_session_factory=platform_session_factory,
                        settings=settings,
                        secret_box=secret_box,
                        engine_pool=engine_pool,
                        inner_model_builder=inner_model_builder,
                        active_stream_id=active_stream_id,
                    )
                    if not revoked_in_stream:
                        revoked_in_stream = True
                        await asyncio.to_thread(_revoke_owner_from_project)
                    return res

                with patch.object(auto_svc, "step_autonomous_task", _step_then_revoke):
                    r_mid_revoke = client.post(
                        f"/api/v1/tenant/analysis/autonomous/tasks/{tid}/stream",
                        headers={**owner_hdr, "Accept": "application/x-ndjson"},
                        json={"max_steps_in_stream": 3},
                    )
                assert r_mid_revoke.status_code == 200, r_mid_revoke.text
                mid_frames = _parse_ndjson(r_mid_revoke.text)
                assert [f["type"] for f in mid_frames] == [
                    "task_snapshot",
                    "step_started",
                    "step_completed",
                    "error",
                ], mid_frames
                assert mid_frames[-1]["status_code"] == 404
                assert mid_frames[-1]["task"] is None
                assert revoked_model_calls == 1

                # 撤权后再次调用 /stream 同步门禁直接返回 404，零新增模型调用
                r_after_revoke = client.post(
                    f"/api/v1/tenant/analysis/autonomous/tasks/{tid}/stream",
                    headers={**owner_hdr, "Accept": "application/x-ndjson"},
                    json={},
                )
                assert r_after_revoke.status_code == 404, r_after_revoke.text
                assert revoked_model_calls == 1
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_q2_04_r1_blocker_reload_failure_on_task_state_changed_and_budget_exhausted(
    platform_admin_url: str,
) -> None:
    """PR #394 R1 阻塞回归（先红后绿）：
    流式循环在 `task_state_changed` 和 `budget_exhausted` 两个分支重读最新快照失败时，
    严禁 `except AppError: pass` 吞错、严禁输出 `done` 帧或回传旧 `last_task`；
    撤权（401/403/404）与任何重读 `AppError` 必须直接下发明确 `error` 帧且 `task is None`。
    """
    enc_key = generate_encryption_key()
    with temporary_platform_database(platform_admin_url) as (_db_name, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        try:
            tenant_a = sample.tenants["A"]
            owner = sample.accounts["李华"]
            peer = sample.accounts["王芳"]
            t_db_url = asyncio.run(_tenant_db_url(p_url, tenant_a.tenant_id))
            for acc in (owner, peer):
                _grant_tenant_role(
                    t_db_url,
                    employee_id=acc.employee_ids_by_tenant["A"],
                    department_id=tenant_a.departments["sales_1"],
                    permission_codes=[
                        AI_ASSISTANT_USE,
                        ANALYSIS_DATASET_READ,
                        ANALYSIS_CANVAS_READ,
                        ANALYSIS_CANVAS_EXECUTE,
                    ],
                )
            settings = _make_test_settings(p_url, enc_key)
            app = create_app(settings=settings)
            with TestClient(app, base_url="https://testserver") as client:
                admin_hdr = _headers(
                    _login_tenant(client, username=tenant_a.initial_admin_username, tenant_id=tenant_a.tenant_id)
                )
                admin_emp_id = str(
                    client.get("/api/v1/session/me", headers=admin_hdr).json()["employee"]["employee_id"]
                )
                owner_hdr = _headers(_login_tenant(client, username=owner.username, tenant_id=tenant_a.tenant_id))
                owner_emp_id = str(owner.employee_ids_by_tenant["A"])
                peer_emp_id = str(peer.employee_ids_by_tenant["A"])

                model_id = asyncio.run(_seed_ai_chat_route(p_url, enc_key=enc_key))
                set_tenant_model_tier_grants(client, admin_hdr, {model_id: "summary"})
                proj_id, _, cv_id = _setup_project_dataset_canvas(
                    client,
                    admin_hdr=admin_hdr,
                    admin_emp_id=admin_emp_id,
                    member_emp_ids=[owner_emp_id, peer_emp_id],
                )

                def _set_project_members(emp_ids: list[str]) -> None:
                    proj_get = client.get(f"/api/v1/tenant/analysis/projects/{proj_id}", headers=admin_hdr)
                    assert proj_get.status_code == 200, proj_get.text
                    rm_r = client.put(
                        f"/api/v1/tenant/analysis/projects/{proj_id}/members",
                        headers=admin_hdr,
                        json={
                            "version": int(proj_get.json()["version"]),
                            "members": [
                                {"grantee_type": "employee", "grantee_id": eid, "role": "analyst"} for eid in emp_ids
                            ],
                        },
                    )
                    assert rm_r.status_code == 200, rm_r.text

                # --- 分支 1A：task_state_changed 后重读快照前撤权（移出项目 -> 404）---
                t1 = str(
                    client.post(
                        "/api/v1/tenant/analysis/autonomous/tasks",
                        headers=owner_hdr,
                        json={"canvas_id": cv_id, "goal": "阻塞回归：task_state_changed 撤权", "max_steps": 3},
                    ).json()["id"]
                )

                async def _step_raise_state_changed_after_revoke(
                    *_args: object,
                    **_kwargs: object,
                ) -> p3_auto.AutonomousTaskItem:
                    await asyncio.to_thread(_set_project_members, [peer_emp_id])
                    raise AppError(
                        ErrorCode.OBJECT_VERSION_CONFLICT,
                        "任务已被暂停或终止",
                        detail={"reason": "task_state_changed", "status": "paused"},
                    )

                with patch.object(auto_svc, "step_autonomous_task", _step_raise_state_changed_after_revoke):
                    r1 = client.post(
                        f"/api/v1/tenant/analysis/autonomous/tasks/{t1}/stream",
                        headers={**owner_hdr, "Accept": "application/x-ndjson"},
                        json={},
                    )
                assert r1.status_code == 200, r1.text
                frames1 = _parse_ndjson(r1.text)
                assert [f["type"] for f in frames1] == ["task_snapshot", "step_started", "error"], frames1
                assert frames1[-1]["status_code"] == 404
                assert frames1[-1]["error"]["code"] == ErrorCode.NOT_FOUND.value
                assert frames1[-1]["task"] is None

                # 恢复项目成员，验证分支 1B（task_state_changed 重读遭遇非 404 错误也不得吞错或回传旧快照）
                _set_project_members([owner_emp_id, peer_emp_id])
                orig_reload = auto_svc._load_live_stream_task_snapshot
                reload_calls_1b = 0

                async def _reload_fail_503_second_time(
                    ctx: TenantContext,
                    *,
                    task_id: UUID,
                    account_id: UUID,
                    employee_id: UUID,
                    platform_session_factory: async_sessionmaker[AsyncSession],
                    engine_pool: TenantEnginePool | None,
                    clock: UtcClock,
                ) -> tuple[
                    TenantContext,
                    p3_auto.AutonomousTaskItem,
                    int,
                    DatasetModelAccessLevel,
                    str | None,
                    str | None,
                ]:
                    nonlocal reload_calls_1b
                    reload_calls_1b += 1
                    if reload_calls_1b >= 2:
                        raise AppError(ErrorCode.AI_UNAVAILABLE, "配置存储短暂不可用")
                    return await orig_reload(
                        ctx,
                        task_id=task_id,
                        account_id=account_id,
                        employee_id=employee_id,
                        platform_session_factory=platform_session_factory,
                        engine_pool=engine_pool,
                        clock=clock,
                    )

                async def _step_raise_state_changed(
                    *_args: object,
                    **_kwargs: object,
                ) -> p3_auto.AutonomousTaskItem:
                    raise AppError(
                        ErrorCode.OBJECT_VERSION_CONFLICT,
                        "任务状态已变更",
                        detail={"reason": "task_state_changed", "status": "paused"},
                    )

                with (
                    patch.object(auto_svc, "step_autonomous_task", _step_raise_state_changed),
                    patch.object(auto_svc, "_load_live_stream_task_snapshot", _reload_fail_503_second_time),
                ):
                    r1b = client.post(
                        f"/api/v1/tenant/analysis/autonomous/tasks/{t1}/stream",
                        headers={**owner_hdr, "Accept": "application/x-ndjson"},
                        json={},
                    )
                assert r1b.status_code == 200, r1b.text
                frames1b = _parse_ndjson(r1b.text)
                assert [f["type"] for f in frames1b] == ["task_snapshot", "step_started", "error"], frames1b
                assert frames1b[-1]["status_code"] == 503
                assert frames1b[-1]["error"]["code"] == ErrorCode.AI_UNAVAILABLE.value
                assert frames1b[-1]["task"] is None

                # --- 分支 2A：budget_exhausted 后重读快照前撤权（移出项目 -> 404）---
                t2 = str(
                    client.post(
                        "/api/v1/tenant/analysis/autonomous/tasks",
                        headers=owner_hdr,
                        json={"canvas_id": cv_id, "goal": "阻塞回归：budget_exhausted 撤权", "max_steps": 3},
                    ).json()["id"]
                )

                async def _step_raise_budget_exhausted_after_revoke(
                    *_args: object,
                    **_kwargs: object,
                ) -> p3_auto.AutonomousTaskItem:
                    await asyncio.to_thread(_set_project_members, [peer_emp_id])
                    raise AppError(
                        ErrorCode.ANALYSIS_LIMIT,
                        "任务预算已耗尽",
                        detail={"reason": "budget_exhausted"},
                    )

                with patch.object(auto_svc, "step_autonomous_task", _step_raise_budget_exhausted_after_revoke):
                    r2 = client.post(
                        f"/api/v1/tenant/analysis/autonomous/tasks/{t2}/stream",
                        headers={**owner_hdr, "Accept": "application/x-ndjson"},
                        json={},
                    )
                assert r2.status_code == 200, r2.text
                frames2 = _parse_ndjson(r2.text)
                assert [f["type"] for f in frames2] == ["task_snapshot", "step_started", "error"], frames2
                assert frames2[-1]["status_code"] == 404
                assert frames2[-1]["error"]["code"] == ErrorCode.NOT_FOUND.value
                assert frames2[-1]["task"] is None

                # 恢复项目成员，验证分支 2B（budget_exhausted 重读遭遇 403 错误同样不得吞错或回传旧快照）
                _set_project_members([owner_emp_id, peer_emp_id])
                reload_calls_2b = 0

                async def _reload_fail_403_second_time(
                    ctx: TenantContext,
                    *,
                    task_id: UUID,
                    account_id: UUID,
                    employee_id: UUID,
                    platform_session_factory: async_sessionmaker[AsyncSession],
                    engine_pool: TenantEnginePool | None,
                    clock: UtcClock,
                ) -> tuple[
                    TenantContext,
                    p3_auto.AutonomousTaskItem,
                    int,
                    DatasetModelAccessLevel,
                    str | None,
                    str | None,
                ]:
                    nonlocal reload_calls_2b
                    reload_calls_2b += 1
                    if reload_calls_2b >= 2:
                        raise AppError(ErrorCode.PERMISSION_DENIED, "会话权限已撤销")
                    return await orig_reload(
                        ctx,
                        task_id=task_id,
                        account_id=account_id,
                        employee_id=employee_id,
                        platform_session_factory=platform_session_factory,
                        engine_pool=engine_pool,
                        clock=clock,
                    )

                async def _step_raise_budget_exhausted(
                    *_args: object,
                    **_kwargs: object,
                ) -> p3_auto.AutonomousTaskItem:
                    raise AppError(
                        ErrorCode.ANALYSIS_LIMIT,
                        "任务预算已耗尽",
                        detail={"reason": "budget_exhausted"},
                    )

                with (
                    patch.object(auto_svc, "step_autonomous_task", _step_raise_budget_exhausted),
                    patch.object(auto_svc, "_load_live_stream_task_snapshot", _reload_fail_403_second_time),
                ):
                    r2b = client.post(
                        f"/api/v1/tenant/analysis/autonomous/tasks/{t2}/stream",
                        headers={**owner_hdr, "Accept": "application/x-ndjson"},
                        json={},
                    )
                assert r2b.status_code == 200, r2b.text
                frames2b = _parse_ndjson(r2b.text)
                assert [f["type"] for f in frames2b] == ["task_snapshot", "step_started", "error"], frames2b
                assert frames2b[-1]["status_code"] == 403
                assert frames2b[-1]["error"]["code"] == ErrorCode.PERMISSION_DENIED.value
                assert frames2b[-1]["task"] is None
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))
