"""第三阶段 HTTP 路由端到端集成测试（真实 PG18）：ML/预测/异常、缓存、调度复核、自主探索及扩展数据源。"""

from __future__ import annotations

import asyncio
import base64
import json
import secrets
from unittest.mock import patch
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from pydantic import SecretStr
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.usage import RequestUsage

from app.ai.gateway import InnerModelBuilder
from app.core.ai_deps import get_ai_inner_model_builder
from app.core.errors import ErrorCode
from app.core.secret_box import generate_encryption_key
from app.core.settings import AppEnv, Settings
from app.main import create_app
from app.modules.data_sources.connector import InspectedColumn, InspectedTable, ProbeConnectionResult
from app.tenancy import dispose_all_tenant_engines
from tests.ai_overrides import set_ai_override
from tests.api.test_ai_chat_confirmations_and_retention_api import _seed_ai_chat_route
from tests.api.test_analysis_chat import set_tenant_model_tier_grants
from tests.conftest import TEST_STORAGE_ROOT, temporary_platform_database
from tests.fixtures.permission_matrix_sample import (
    GOLDEN_ACCOUNT_PASSWORD,
    build_golden_sample,
    cleanup_golden_sample,
)


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "X-Requested-With": "XMLHttpRequest"}


def _login_tenant(client: TestClient, *, username: str, tenant_id: UUID) -> str:
    client.cookies.clear()
    r1 = client.post("/api/v1/session/login", json={"login": username, "password": GOLDEN_ACCOUNT_PASSWORD})
    assert r1.status_code == 200, r1.text
    r2 = client.post(
        "/api/v1/session/tenant",
        headers=_headers(r1.json()["access_token"]),
        json={"tenant_id": str(tenant_id)},
    )
    assert r2.status_code == 200, r2.text
    client.cookies.clear()
    return str(r2.json()["access_token"])


def _build_phase3_autonomous_model_builder() -> InnerModelBuilder:
    def _respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        raw_ctx: dict[str, object] = {}
        for msg in reversed(messages):
            for part in getattr(msg, "parts", ()):
                content = getattr(part, "content", None)
                if isinstance(content, str) and content.startswith('[{"source":"autonomous_context"'):
                    fragments = json.loads(content)
                    if isinstance(fragments, list) and fragments and isinstance(fragments[0], dict):
                        raw_ctx = fragments[0]
                    break
        requested = raw_ctx.get("requested_action")
        mode = raw_ctx.get("mode")
        if mode == "proactive_insight":
            payload: dict[str, object] = {
                "action_kind": "profile_schema",
                "rationale": "核准模型完成三期市场序列画布主动巡检。",
                "proposed_findings": [
                    {
                        "category": "hypothesis",
                        "title": "各月度营收可能存在显著离群峰值",
                        "detail": "建议在工作副本对 revenue 追加异常监测并执行验收。",
                        "confidence": "medium",
                    },
                    {
                        "category": "recommendation",
                        "title": "建议结合预测与异常监测双分支核实趋势",
                        "detail": "先在工作副本验证节点配置，再写入个人草稿执行。",
                        "confidence": "high",
                    },
                ],
            }
        elif isinstance(requested, str) and requested:
            payload = {
                "action_kind": requested,
                "rationale": f"核准模型确认执行「{requested}」步骤。",
                "proposed_findings": [],
            }
        else:
            payload = {
                "action_kind": "profile_schema",
                "rationale": "核准模型先盘点画布结构。",
                "proposed_findings": [],
            }
        tool_name = info.output_tools[0].name if info.output_tools else "final_result"
        return ModelResponse(
            parts=[ToolCallPart(tool_name=tool_name, args=payload)],
            usage=RequestUsage(input_tokens=260, output_tokens=140),
        )

    return lambda _target, _timeout: (FunctionModel(_respond), None)


def _build_market_series_csv() -> str:
    rows = ["month,brand,ad_spend,revenue"]
    for idx in range(1, 13):
        month = f"2026-{idx:02d}"
        spend = 100 + idx * 10
        revenue = 300 + idx * 35 if idx != 10 else 2800
        rows.append(f"{month},BrandA,{spend},{revenue}")
    return "\n".join(rows) + "\n"


def test_phase3_http_routes_end_to_end_ml_cache_schedules_autonomous_and_connectors(
    platform_admin_url: str,
) -> None:
    enc_key = generate_encryption_key()
    with temporary_platform_database(platform_admin_url) as (_db_name, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        settings = Settings(
            platform_database_url=SecretStr(p_url),
            token_signing_key=SecretStr(secrets.token_hex(32)),
            config_encryption_key=SecretStr(enc_key),
            app_env=AppEnv.TEST,
            file_storage_root=TEST_STORAGE_ROOT,
        )
        app = create_app(settings=settings)
        tenant_a = sample.tenants["A"]
        try:
            with TestClient(app, base_url="https://testserver") as client:
                tok = _login_tenant(
                    client,
                    username=tenant_a.initial_admin_username,
                    tenant_id=tenant_a.tenant_id,
                )
                hdr = _headers(tok)

                # 1. 创建持久化非涉人市场时间序列文件数据集
                csv_b64 = base64.b64encode(_build_market_series_csv().encode("utf-8")).decode("ascii")
                ds_resp = client.post(
                    "/api/v1/tenant/analysis/datasets/file",
                    headers=hdr,
                    json={
                        "name": "三期市场月度销售序列",
                        "original_filename": "market_series.csv",
                        "batch_label": "2026全年月度",
                        "xlsx": csv_b64,
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": [
                            {"index": 1, "name": "month", "kind": "dimension"},
                            {"index": 2, "name": "brand", "kind": "dimension"},
                            {"index": 3, "name": "ad_spend", "kind": "measure"},
                            {"index": 4, "name": "revenue", "kind": "measure"},
                        ],
                    },
                )
                assert ds_resp.status_code == 200, ds_resp.text
                dataset_id = ds_resp.json()["id"]

                # 2. 保存含三期异常检测 + 时序预测 + 受控回归算子的画布并经 HTTP 执行
                canvas_def = {
                    "schema_version": 2,
                    "nodes": [
                        {
                            "id": "src",
                            "type": "dataset",
                            "config_version": 1,
                            "config": {"dataset_id": dataset_id},
                        },
                        {
                            "id": "anom",
                            "type": "anomaly_detect",
                            "config_version": 1,
                            "config": {
                                "value_column": "revenue",
                                "method": "mad_z",
                                "threshold": 3.0,
                            },
                        },
                        {
                            "id": "fcst",
                            "type": "ts_forecast",
                            "config_version": 1,
                            "config": {
                                "time_column": "month",
                                "value_column": "revenue",
                                "method": "holt_linear",
                                "horizon": 3,
                            },
                        },
                        {
                            "id": "reg",
                            "type": "ml_supervised",
                            "config_version": 1,
                            "config": {
                                "task_kind": "regression",
                                "feature_columns": ["ad_spend"],
                                "target_column": "revenue",
                                "test_ratio": 0.25,
                            },
                        },
                    ],
                    "edges": [
                        {
                            "id": "e1",
                            "source": "src",
                            "source_port": "output",
                            "target": "anom",
                            "target_port": "main",
                            "ordinal": 0,
                        },
                        {
                            "id": "e2",
                            "source": "src",
                            "source_port": "output",
                            "target": "fcst",
                            "target_port": "main",
                            "ordinal": 0,
                        },
                        {
                            "id": "e3",
                            "source": "src",
                            "source_port": "output",
                            "target": "reg",
                            "target_port": "main",
                            "ordinal": 0,
                        },
                    ],
                }
                c_resp = client.post(
                    "/api/v1/tenant/analysis/canvases",
                    headers=hdr,
                    json={"name": "三期高级分析与预测画布", "definition": canvas_def},
                )
                assert c_resp.status_code == 200, c_resp.text
                canvas_id = c_resp.json()["id"]

                # 首次执行开启增量缓存：应写入缓存，且三个 ML/异常/预测节点返回 evaluation 与 limitation_notice
                exec1 = client.post(
                    f"/api/v1/tenant/analysis/canvases/{canvas_id}/execute",
                    headers=hdr,
                    json={"version": 1, "use_cache": True},
                )
                assert exec1.status_code == 200, exec1.text
                nodes_by_id = {n["node_id"]: n for n in exec1.json()["nodes"]}
                assert nodes_by_id["anom"]["cache_hit"] is False
                assert nodes_by_id["anom"]["evaluation"]["limitation_notice"]
                assert any(r["is_anomaly"] is True for r in nodes_by_id["anom"]["rows"])
                assert nodes_by_id["fcst"]["evaluation"]["limitation_notice"]
                assert any(r["record_kind"] == "forecast" for r in nodes_by_id["fcst"]["rows"])
                assert "r2" in nodes_by_id["reg"]["evaluation"]
                assert nodes_by_id["reg"]["evaluation"]["limitation_notice"]

                # 3. 核验增量缓存列表、二次命中一致性与手动清除
                cache_list = client.get(f"/api/v1/tenant/analysis/canvases/{canvas_id}/cache", headers=hdr)
                assert cache_list.status_code == 200, cache_list.text
                assert cache_list.json()["total"] >= 3

                exec2 = client.post(
                    f"/api/v1/tenant/analysis/canvases/{canvas_id}/execute",
                    headers=hdr,
                    json={"version": 1, "node_id": "fcst", "use_cache": True},
                )
                assert exec2.status_code == 200, exec2.text
                exec2_nodes = {n["node_id"]: n for n in exec2.json()["nodes"]}
                assert "fcst" in exec2_nodes
                fcst_cached = exec2_nodes["fcst"]
                assert fcst_cached["cache_hit"] is True
                assert fcst_cached["rows"] == nodes_by_id["fcst"]["rows"]
                assert fcst_cached["evaluation"] == nodes_by_id["fcst"]["evaluation"]

                purge_resp = client.delete(
                    f"/api/v1/tenant/analysis/canvases/{canvas_id}/cache",
                    headers=hdr,
                    params={"owner_only": "false"},
                )
                assert purge_resp.status_code == 200, purge_resp.text
                assert purge_resp.json()["purged_count"] >= 3
                assert purge_resp.json()["released_file_count"] >= 3

                cleanup_resp = client.post("/api/v1/tenant/analysis/cache/cleanup", headers=hdr)
                assert cleanup_resp.status_code == 200, cleanup_resp.text

                # 4. 定时调度 + 自动定期报告人工复核门禁 HTTP 闭环
                rep_resp = client.post(
                    "/api/v1/tenant/analysis/reports",
                    headers=hdr,
                    json={
                        "title": "三期月度异常自动周报",
                        "mode": "static",
                        "blocks": [
                            {
                                "block_id": "b1",
                                "block_type": "canvas_table",
                                "title": "异常检测结果",
                                "canvas_id": canvas_id,
                                "node_id": "anom",
                                "port": "output",
                            }
                        ],
                    },
                )
                assert rep_resp.status_code == 200, rep_resp.text
                report_id = rep_resp.json()["id"]

                sched_resp = client.post(
                    "/api/v1/tenant/analysis/schedules",
                    headers=hdr,
                    json={
                        "name": "每周一自动生成异常报告草稿",
                        "target_kind": "auto_report",
                        "report_id": report_id,
                        "trigger_kind": "cron",
                        "cron_expr": "0 9 * * 1",
                        "timezone": "Asia/Shanghai",
                    },
                )
                assert sched_resp.status_code == 200, sched_resp.text
                schedule_id = sched_resp.json()["id"]

                # 暂停 -> 恢复 -> 幂等触发进入 pending_review
                assert (
                    client.post(f"/api/v1/tenant/analysis/schedules/{schedule_id}/pause", headers=hdr).status_code
                    == 200
                )
                assert (
                    client.post(f"/api/v1/tenant/analysis/schedules/{schedule_id}/resume", headers=hdr).status_code
                    == 200
                )

                trig1 = client.post(
                    f"/api/v1/tenant/analysis/schedules/{schedule_id}/trigger",
                    headers=hdr,
                    json={"idempotency_key": "week-2026-50", "trigger_source": "manual"},
                )
                assert trig1.status_code == 200, trig1.text
                run1 = trig1.json()
                assert run1["status"] == "pending_review"
                assert run1["delivered_at"] is None
                assert run1["published_snapshot_version"] is None
                # 运行台账仅暴露安全元数据摘要，绝不含 frozen_blocks 明细行
                assert "frozen_blocks" not in (run1["draft_report_snapshot"] or {})

                runs_list_resp = client.get(f"/api/v1/tenant/analysis/schedules/{schedule_id}/runs", headers=hdr)
                assert runs_list_resp.status_code == 200, runs_list_resp.text
                listed_run = runs_list_resp.json()["items"][0]
                assert "frozen_blocks" not in (listed_run["draft_report_snapshot"] or {})

                # 独立草稿详情接口按当前查看者实时权限核验后返回完整 frozen_blocks
                draft_resp = client.get(
                    f"/api/v1/tenant/analysis/schedules/{schedule_id}/runs/{run1['id']}/draft",
                    headers=hdr,
                )
                assert draft_resp.status_code == 200, draft_resp.text
                assert draft_resp.json()["run_id"] == run1["id"]
                assert len(draft_resp.json()["draft_report_snapshot"]["frozen_blocks"]) >= 1

                # 重放同一幂等键不重复执行
                trig2 = client.post(
                    f"/api/v1/tenant/analysis/schedules/{schedule_id}/trigger",
                    headers=hdr,
                    json={"idempotency_key": "week-2026-50", "trigger_source": "manual"},
                )
                assert trig2.status_code == 200, trig2.text
                assert trig2.json()["id"] == run1["id"]
                assert trig2.json()["deduplicated"] is True

                # 人类复核批准发布不可变静态报告快照
                rev_resp = client.post(
                    f"/api/v1/tenant/analysis/schedules/{schedule_id}/runs/{run1['id']}/review",
                    headers=hdr,
                    json={"action": "approve", "review_note": "数据核验无误，批准发布"},
                )
                assert rev_resp.status_code == 200, rev_resp.text
                assert rev_resp.json()["status"] == "published"
                assert rev_resp.json()["published_snapshot_version"] == 1
                assert rev_resp.json()["delivered_at"] is not None

                snap_resp = client.get(f"/api/v1/tenant/analysis/reports/{report_id}/snapshots/1", headers=hdr)
                assert snap_resp.status_code == 200, snap_resp.text

                # 5. 有界自主探索、工作副本隔离、单步 Undo、应用到个人草稿、预算看板与主动洞察开关
                # 5a. 未配置 analysis_chat 主备模型路由时严格 Fail-Closed 503（即使写入随机 UUID 授权也绝不放行）
                set_tenant_model_tier_grants(client, hdr, {uuid4(): "detail"})
                unrouted_start = client.post(
                    "/api/v1/tenant/analysis/autonomous/tasks",
                    headers=hdr,
                    json={"canvas_id": canvas_id, "goal": "无路由时即便随机模型授权也应 Fail-Closed", "max_steps": 2},
                )
                assert unrouted_start.status_code == 503, unrouted_start.text
                assert (unrouted_start.json().get("detail") or {}).get("reason") == "route_not_configured"

                # 5b. 写入真实 analysis_chat 平台路由：主模型未获授权（仅有无关随机 UUID 授权）仍 Fail-Closed 403
                real_model_id = asyncio.run(_seed_ai_chat_route(p_url, enc_key=enc_key))
                denied_start = client.post(
                    "/api/v1/tenant/analysis/autonomous/tasks",
                    headers=hdr,
                    json={"canvas_id": canvas_id, "goal": "未授权真实主模型尝试启动", "max_steps": 2},
                )
                assert denied_start.status_code == 403, denied_start.text
                assert (denied_start.json().get("detail") or {}).get("reason") == "model_not_authorized"

                set_tenant_model_tier_grants(client, hdr, {real_model_id: "summary"})
                set_ai_override(app, get_ai_inner_model_builder, _build_phase3_autonomous_model_builder())
                before_canvas = client.get(f"/api/v1/tenant/analysis/canvases/{canvas_id}", headers=hdr).json()
                t_start = client.post(
                    "/api/v1/tenant/analysis/autonomous/tasks",
                    headers=hdr,
                    json={"canvas_id": canvas_id, "goal": "排查收入异常峰值原因", "max_steps": 3},
                )
                assert t_start.status_code == 200, t_start.text
                task_id = t_start.json()["id"]

                # 中文业务词“聚焦收入列”未精确匹配到列名 revenue 时必须 422 要求澄清，绝不静默代选首个度量
                clarify_step = client.post(
                    f"/api/v1/tenant/analysis/autonomous/tasks/{task_id}/step",
                    headers=hdr,
                    json={"action_kind": "add_anomaly_check", "instruction": "聚焦收入列"},
                )
                assert clarify_step.status_code == 422, clarify_step.text
                assert (clarify_step.json().get("detail") or {}).get("reason") == (
                    "autonomous_field_clarification_required"
                )
                assert "revenue" in (clarify_step.json().get("detail") or {}).get("available_measures", [])

                t_step = client.post(
                    f"/api/v1/tenant/analysis/autonomous/tasks/{task_id}/step",
                    headers=hdr,
                    json={"action_kind": "add_anomaly_check", "instruction": "对 revenue 做异常检测"},
                )
                assert t_step.status_code == 200, t_step.text
                assert t_step.json()["used_steps"] == 1
                assert t_step.json()["used_tokens"] == 400
                assert t_step.json()["tokens_is_estimated"] is False
                assert t_step.json()["actual_cost_cny"] is not None
                assert t_step.json()["nodes_executed"] is True
                assert t_step.json()["steps"][-1]["nodes_executed"] is True
                assert t_step.json()["steps"][-1]["execution_status"] == "executed"
                assert t_step.json()["steps"][-1]["decision_source"] == "model"
                assert t_step.json()["steps"][-1]["model_id"] == str(real_model_id)
                assert t_step.json()["steps"][-1]["decision_rationale"]
                assert t_step.json()["steps"][-1]["ai_run_id"]
                assert t_step.json()["working_plan_json"]["nodes"][-1]["config"]["value_column"] == "revenue"
                assert len(t_step.json()["findings"]) >= 1
                assert any(
                    f["category"] == "statistical_finding" and f["execution_verified"] is True
                    for f in t_step.json()["findings"]
                )
                assert all(
                    f["category"] in {"fact", "statistical_finding", "hypothesis", "recommendation", "limitation"}
                    and (f["category"] != "statistical_finding" or f["execution_verified"] is True)
                    for f in t_step.json()["findings"]
                )

                # 正式画布绝不被自主探索直接修改
                after_canvas = client.get(f"/api/v1/tenant/analysis/canvases/{canvas_id}", headers=hdr).json()
                assert after_canvas["definition"] == before_canvas["definition"]

                # 单步 Undo -> 暂停 -> 恢复 -> 应用到个人草稿 -> 停止
                t_undo = client.post(f"/api/v1/tenant/analysis/autonomous/tasks/{task_id}/undo", headers=hdr)
                assert t_undo.status_code == 200, t_undo.text
                assert t_undo.json()["steps"][-1]["status"] == "undone"
                assert (
                    client.post(f"/api/v1/tenant/analysis/autonomous/tasks/{task_id}/pause", headers=hdr).status_code
                    == 200
                )
                assert (
                    client.post(f"/api/v1/tenant/analysis/autonomous/tasks/{task_id}/resume", headers=hdr).status_code
                    == 200
                )
                t_apply = client.post(f"/api/v1/tenant/analysis/autonomous/tasks/{task_id}/apply-draft", headers=hdr)
                assert t_apply.status_code == 200, t_apply.text
                assert t_apply.json()["applied_to_draft"] is True
                assert (
                    client.post(f"/api/v1/tenant/analysis/autonomous/tasks/{task_id}/stop", headers=hdr).status_code
                    == 200
                )

                budget_resp = client.get("/api/v1/tenant/analysis/autonomous/budget", headers=hdr)
                assert budget_resp.status_code == 200, budget_resp.text
                assert budget_resp.json()["total_tasks"] >= 1
                assert budget_resp.json()["proactive_insights_disabled"] is False

                # 主动洞察启用 -> 生成成功；租户关闭开关后 -> POST 403 且 GET disabled=true
                pro_on = client.post(
                    f"/api/v1/tenant/analysis/canvases/{canvas_id}/proactive-insights",
                    headers=hdr,
                    json={"goal": "巡检市场月度异常"},
                )
                assert pro_on.status_code == 200, pro_on.text
                assert pro_on.json()["disabled"] is False
                assert len(pro_on.json()["findings"]) >= 1

                cur_settings = client.get("/api/v1/tenant/settings", headers=hdr)
                assert cur_settings.status_code == 200, cur_settings.text
                cfg_off = client.put(
                    "/api/v1/tenant/settings",
                    headers=hdr,
                    json={
                        "expected_version": cur_settings.json()["config_version"],
                        "changes": [{"key": "analysis.proactive_insights_disabled", "action": "set", "value": True}],
                    },
                )
                assert cfg_off.status_code == 200, cfg_off.text

                pro_off_post = client.post(
                    f"/api/v1/tenant/analysis/canvases/{canvas_id}/proactive-insights",
                    headers=hdr,
                    json={"goal": "关闭后尝试触发"},
                )
                assert pro_off_post.status_code == 403, pro_off_post.text
                assert pro_off_post.json()["detail"]["reason"] == "proactive_insights_disabled"

                pro_off_get = client.get(
                    f"/api/v1/tenant/analysis/canvases/{canvas_id}/proactive-insights", headers=hdr
                )
                assert pro_off_get.status_code == 200, pro_off_get.text
                assert pro_off_get.json()["disabled"] is True
                assert pro_off_get.json()["findings"] == []

                # 6. 扩展只读连接器 HTTP CRUD + 凭据防重定向 + 探活/表结构探测分发
                ext_create = client.post(
                    "/api/v1/tenant/data-sources",
                    headers=hdr,
                    json={
                        "code": "mkt_http_api",
                        "name": "外部市场只读 HTTP API",
                        "db_kind": "http_json",
                        "host": "api.market-example.com",
                        "port": 443,
                        "database_name": "market_api",
                        "schema_name": "public",
                        "username": "ro_client",
                        "password": "BearerToken#2026Secret",
                        "ssl_mode": "require",
                        "allowed_tables": ["v1/monthly_sales"],
                        "connector_config": {
                            "endpoint_path": "/analytics",
                            "records_path": "data.items",
                            "auth_header_mode": "bearer",
                            "query_timeout_seconds": 8,
                            "max_bytes": 1048576,
                        },
                    },
                )
                assert ext_create.status_code == 201, ext_create.text
                ext_ds = ext_create.json()
                assert ext_ds["db_kind"] == "http_json"
                assert ext_ds["connector_config"]["endpoint_path"] == "/analytics"
                assert ext_ds["connector_config"]["records_path"] == "data.items"
                assert "BearerToken#2026Secret" not in ext_create.text

                # 修改 endpoint_path 但未重填密码时，防凭据重定向外泄必须拦截
                ext_redirect_block = client.patch(
                    f"/api/v1/tenant/data-sources/{ext_ds['id']}",
                    headers=hdr,
                    json={
                        "expected_version": 1,
                        "name": ext_ds["name"],
                        "host": ext_ds["host"],
                        "port": ext_ds["port"],
                        "database_name": ext_ds["database_name"],
                        "schema_name": ext_ds["schema_name"],
                        "username": ext_ds["username"],
                        "ssl_mode": "require",
                        "allowed_tables": ["v1/monthly_sales"],
                        "connector_config": {
                            "endpoint_path": "/evil_sink",
                            "records_path": "data.items",
                            "auth_header_mode": "bearer",
                        },
                    },
                )
                assert ext_redirect_block.status_code == 422, ext_redirect_block.text
                assert ext_redirect_block.json()["code"] == ErrorCode.VALIDATION_FAILED

                # 通过 mock 扩展连接器传输验证 test-connection 与 tables 分发均走扩展连接器而非 psycopg
                with (
                    patch(
                        "app.modules.data_sources.service.probe_extended_connection_sync",
                        return_value=ProbeConnectionResult(
                            ok=True,
                            latency_ms=12,
                            server_version="http_json",
                            message="只读 HTTP JSON 连接测试成功",
                        ),
                    ),
                    patch(
                        "app.modules.data_sources.service.inspect_extended_tables_sync",
                        return_value=[
                            InspectedTable(
                                table_name="v1/monthly_sales",
                                exists_in_schema=True,
                                columns=(
                                    InspectedColumn("brand", "text", "text", False, 1),
                                    InspectedColumn("revenue", "double precision", "float8", False, 2),
                                ),
                            )
                        ],
                    ),
                ):
                    t_conn = client.post(f"/api/v1/tenant/data-sources/{ext_ds['id']}/test-connection", headers=hdr)
                    assert t_conn.status_code == 200, t_conn.text
                    assert t_conn.json()["ok"] is True

                    t_tbls = client.get(f"/api/v1/tenant/data-sources/{ext_ds['id']}/tables", headers=hdr)
                    assert t_tbls.status_code == 200, t_tbls.text
                    assert t_tbls.json()["tables"][0]["table_name"] == "v1/monthly_sales"
                    assert [c["column_name"] for c in t_tbls.json()["tables"][0]["columns"]] == ["brand", "revenue"]
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_p3_astra_r1_cache_summary_split_upstream_reuse_and_invalidation(
    platform_admin_url: str,
) -> None:
    """Astra R1 阻塞项 2 回归：SummaryNode/AggregateNode 缓存命中零 500、
    SplitNode 双端口缓存、整图上游缓存复用与规则/子流程升版失效。"""
    enc_key = generate_encryption_key()
    with temporary_platform_database(platform_admin_url) as (_db_name, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        settings = Settings(
            platform_database_url=SecretStr(p_url),
            token_signing_key=SecretStr(secrets.token_hex(32)),
            config_encryption_key=SecretStr(enc_key),
            app_env=AppEnv.TEST,
            file_storage_root=TEST_STORAGE_ROOT,
        )
        app = create_app(settings=settings)
        tenant_a = sample.tenants["A"]
        try:
            with TestClient(app, base_url="https://testserver") as client:
                tok = _login_tenant(
                    client,
                    username=tenant_a.initial_admin_username,
                    tenant_id=tenant_a.tenant_id,
                )
                hdr = _headers(tok)

                csv_text = (
                    "month,brand,ad_spend,revenue\n"
                    "2026-01,BrandA,100,150\n"
                    "2026-02,BrandA,120,80\n"
                    "2026-01,BrandB,90,260\n"
                    "2026-02,BrandB,110,50\n"
                )
                ds_resp = client.post(
                    "/api/v1/tenant/analysis/datasets/file",
                    headers=hdr,
                    json={
                        "name": "R1缓存回归底表",
                        "original_filename": "cache_r1.csv",
                        "batch_label": "第一批",
                        "xlsx": base64.b64encode(csv_text.encode("utf-8")).decode("ascii"),
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": [
                            {"index": 1, "name": "month", "kind": "dimension"},
                            {"index": 2, "name": "brand", "kind": "dimension"},
                            {"index": 3, "name": "ad_spend", "kind": "measure"},
                            {"index": 4, "name": "revenue", "kind": "measure"},
                        ],
                    },
                )
                assert ds_resp.status_code == 200, ds_resp.text
                dataset_id = ds_resp.json()["id"]

                # 1. AggregateNode（含 AI 问答证据回执）+ SplitNode（matched / unmatched 双端口）缓存命中与零 500 回归
                summary_split_def = {
                    "schema_version": 2,
                    "nodes": [
                        {"id": "src", "type": "dataset", "config_version": 1, "config": {"dataset_id": dataset_id}},
                        {
                            "id": "agg",
                            "type": "aggregate",
                            "config_version": 1,
                            "config": {
                                "groups": ["brand"],
                                "measures": [{"op": "sum", "column": "revenue", "alias": "rev_sum"}],
                                "display": "table",
                            },
                        },
                        {
                            "id": "sp",
                            "type": "split",
                            "config_version": 1,
                            "config": {"column": "revenue", "op": "gt", "value": 100},
                        },
                    ],
                    "edges": [
                        {
                            "id": "e1",
                            "source": "src",
                            "source_port": "output",
                            "target": "agg",
                            "target_port": "main",
                            "ordinal": 0,
                        },
                        {
                            "id": "e2",
                            "source": "src",
                            "source_port": "output",
                            "target": "sp",
                            "target_port": "main",
                            "ordinal": 0,
                        },
                    ],
                }
                c_resp = client.post(
                    "/api/v1/tenant/analysis/canvases",
                    headers=hdr,
                    json={"name": "R1汇总与分流缓存画布", "definition": summary_split_def},
                )
                assert c_resp.status_code == 200, c_resp.text
                c_id = c_resp.json()["id"]

                # 基线：use_cache=False
                base_exec = client.post(
                    f"/api/v1/tenant/analysis/canvases/{c_id}/execute",
                    headers=hdr,
                    json={"version": 1, "use_cache": False},
                )
                assert base_exec.status_code == 200, base_exec.text
                base_by_port = {(n["node_id"], n["port"]): n for n in base_exec.json()["nodes"]}
                assert ("agg", "output") in base_by_port
                assert ("sp", "matched") in base_by_port
                assert ("sp", "unmatched") in base_by_port

                # 首次 use_cache=True：写缓存（含 agg + sp:matched + sp:unmatched），不得 500
                run1 = client.post(
                    f"/api/v1/tenant/analysis/canvases/{c_id}/execute",
                    headers=hdr,
                    json={"version": 1, "use_cache": True},
                )
                assert run1.status_code == 200, run1.text
                r1_by_port = {(n["node_id"], n["port"]): n for n in run1.json()["nodes"]}
                assert r1_by_port[("agg", "output")]["cache_hit"] is False
                assert r1_by_port[("sp", "matched")]["cache_hit"] is False
                assert r1_by_port[("sp", "unmatched")]["cache_hit"] is False

                def _sorted_rows(rows: list[dict[str, object]]) -> list[str]:
                    return sorted(json.dumps(r, sort_keys=True, ensure_ascii=False) for r in rows)

                # 定点预览 agg（use_cache=True）：必须 200（绝不 500 evidence.py:74）
                # 且 cache_hit=True，行与证据与基线一致
                prev_agg = client.post(
                    f"/api/v1/tenant/analysis/canvases/{c_id}/execute",
                    headers=hdr,
                    json={"version": 1, "node_id": "agg", "use_cache": True},
                )
                assert prev_agg.status_code == 200, prev_agg.text
                prev_body = prev_agg.json()
                prev_nodes = {(n["node_id"], n["port"]): n for n in prev_body["nodes"]}
                assert prev_nodes[("agg", "output")]["cache_hit"] is True
                assert prev_nodes[("agg", "output")].get("evidence"), "缓存命中仍须签发完整 AI 证据回执"
                assert prev_nodes[("agg", "output")].get("node_evidence") is not None
                assert _sorted_rows(prev_nodes[("agg", "output")]["rows"]) == _sorted_rows(
                    base_by_port[("agg", "output")]["rows"]
                )

                # 二次整图 use_cache=True：agg 与 SplitNode matched/unmatched 双端口全部命中且与基线逐行一致
                run2 = client.post(
                    f"/api/v1/tenant/analysis/canvases/{c_id}/execute",
                    headers=hdr,
                    json={"version": 1, "use_cache": True},
                )
                assert run2.status_code == 200, run2.text
                r2_by_port = {(n["node_id"], n["port"]): n for n in run2.json()["nodes"]}
                for key in (("agg", "output"), ("sp", "matched"), ("sp", "unmatched")):
                    assert r2_by_port[key]["cache_hit"] is True
                    assert _sorted_rows(r2_by_port[key]["rows"]) == _sorted_rows(base_by_port[key]["rows"])

                # 2. 整图上游增量复用：src -> flt -> agg1 写入缓存后改下游为 agg2 -> flt 命中缓存而 agg2 未命中
                reuse_v1 = {
                    "schema_version": 2,
                    "nodes": [
                        {"id": "src", "type": "dataset", "config_version": 1, "config": {"dataset_id": dataset_id}},
                        {
                            "id": "flt",
                            "type": "filter",
                            "config_version": 1,
                            "config": {"column": "revenue", "op": "gt", "value": 60},
                        },
                        {
                            "id": "agg1",
                            "type": "aggregate",
                            "config_version": 1,
                            "config": {
                                "groups": ["brand"],
                                "measures": [{"op": "sum", "column": "revenue", "alias": "rev_sum"}],
                                "display": "table",
                            },
                        },
                    ],
                    "edges": [
                        {
                            "id": "e1",
                            "source": "src",
                            "source_port": "output",
                            "target": "flt",
                            "target_port": "main",
                            "ordinal": 0,
                        },
                        {
                            "id": "e2",
                            "source": "flt",
                            "source_port": "output",
                            "target": "agg1",
                            "target_port": "main",
                            "ordinal": 0,
                        },
                    ],
                }
                c2_resp = client.post(
                    "/api/v1/tenant/analysis/canvases",
                    headers=hdr,
                    json={"name": "R1上游缓存复用画布", "definition": reuse_v1},
                )
                assert c2_resp.status_code == 200, c2_resp.text
                c2_id = c2_resp.json()["id"]

                first_c2 = client.post(
                    f"/api/v1/tenant/analysis/canvases/{c2_id}/execute",
                    headers=hdr,
                    json={"version": 1, "use_cache": True},
                )
                assert first_c2.status_code == 200, first_c2.text

                reuse_v2 = {
                    "schema_version": 2,
                    "nodes": [
                        reuse_v1["nodes"][0],
                        reuse_v1["nodes"][1],
                        {
                            "id": "agg2",
                            "type": "aggregate",
                            "config_version": 1,
                            "config": {
                                "groups": ["month"],
                                "measures": [{"op": "sum", "column": "ad_spend", "alias": "spend_sum"}],
                                "display": "table",
                            },
                        },
                    ],
                    "edges": [
                        reuse_v1["edges"][0],
                        {
                            "id": "e2_new",
                            "source": "flt",
                            "source_port": "output",
                            "target": "agg2",
                            "target_port": "main",
                            "ordinal": 0,
                        },
                    ],
                }
                upd_c2 = client.post(
                    "/api/v1/tenant/analysis/canvases",
                    headers=hdr,
                    json={"id": c2_id, "version": 1, "name": "R1上游缓存复用画布", "definition": reuse_v2},
                )
                assert upd_c2.status_code == 200, upd_c2.text

                second_c2 = client.post(
                    f"/api/v1/tenant/analysis/canvases/{c2_id}/execute",
                    headers=hdr,
                    json={"version": 2, "use_cache": True},
                )
                assert second_c2.status_code == 200, second_c2.text
                s2_map = {n["node_id"]: n for n in second_c2.json()["nodes"]}
                assert s2_map["flt"]["cache_hit"] is True
                assert s2_map["agg2"]["cache_hit"] is False

                # 3. 规则集与子流程升版必须自动失效节点缓存（cache_hit=False）
                rule_resp = client.post(
                    "/api/v1/tenant/analysis/rules",
                    headers=hdr,
                    json={
                        "name": "R1品牌归一规则",
                        "description": "测试缓存升版失效",
                        "rules": [{"source": "BrandA", "target": "品牌甲"}],
                    },
                )
                assert rule_resp.status_code == 200, rule_resp.text
                rule_set_id = rule_resp.json()["id"]

                sub_resp = client.post(
                    "/api/v1/tenant/analysis/subflows",
                    headers=hdr,
                    json={
                        "name": "R1子流程",
                        "description": "测试子流程缓存失效",
                        "input_ports": [{"name": "in", "label": "输入", "node_id": "sub_flt", "port": "main"}],
                        "output_ports": [{"name": "out", "label": "输出", "node_id": "sub_flt", "port": "output"}],
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "sub_flt",
                                    "type": "filter",
                                    "config_version": 1,
                                    "config": {"column": "revenue", "op": "gt", "value": 40},
                                }
                            ],
                            "edges": [],
                        },
                    },
                )
                assert sub_resp.status_code == 200, sub_resp.text
                subflow_id = sub_resp.json()["id"]

                rs_canvas_def = {
                    "schema_version": 2,
                    "nodes": [
                        {"id": "src", "type": "dataset", "config_version": 1, "config": {"dataset_id": dataset_id}},
                        {
                            "id": "std",
                            "type": "standardize",
                            "config_version": 1,
                            "config": {
                                "column": "brand",
                                "rule_set_id": rule_set_id,
                                "rule_version": 1,
                                "rule_set_name": "R1品牌归一规则",
                                "rules": [{"kind": "exact_map", "mapping": {"BrandA": "品牌甲"}}],
                            },
                        },
                        {
                            "id": "sub",
                            "type": "subflow",
                            "config_version": 1,
                            "config": {
                                "subflow_id": subflow_id,
                                "subflow_version": 1,
                                "subflow_name": "R1子流程",
                                "steps": [
                                    {
                                        "id": "sub_flt",
                                        "type": "filter",
                                        "config_version": 1,
                                        "config": {"column": "revenue", "op": "gt", "value": 40},
                                    }
                                ],
                            },
                        },
                    ],
                    "edges": [
                        {
                            "id": "e1",
                            "source": "src",
                            "source_port": "output",
                            "target": "std",
                            "target_port": "main",
                            "ordinal": 0,
                        },
                        {
                            "id": "e2",
                            "source": "std",
                            "source_port": "output",
                            "target": "sub",
                            "target_port": "main",
                            "ordinal": 0,
                        },
                    ],
                }
                c3_resp = client.post(
                    "/api/v1/tenant/analysis/canvases",
                    headers=hdr,
                    json={"name": "R1规则与子流程缓存画布", "definition": rs_canvas_def},
                )
                assert c3_resp.status_code == 200, c3_resp.text
                c3_id = c3_resp.json()["id"]

                rs_run1 = client.post(
                    f"/api/v1/tenant/analysis/canvases/{c3_id}/execute",
                    headers=hdr,
                    json={"version": 1, "use_cache": True},
                )
                assert rs_run1.status_code == 200, rs_run1.text
                rs_run2 = client.post(
                    f"/api/v1/tenant/analysis/canvases/{c3_id}/execute",
                    headers=hdr,
                    json={"version": 1, "use_cache": True},
                )
                assert rs_run2.status_code == 200, rs_run2.text
                rs2_map = {n["node_id"]: n for n in rs_run2.json()["nodes"]}
                assert rs2_map["std"]["cache_hit"] is True
                assert rs2_map["sub"]["cache_hit"] is True

                # 规则集发布 v2 -> std 与下游 sub 缓存立即失效
                pub_rule = client.post(
                    f"/api/v1/tenant/analysis/rules/{rule_set_id}/versions",
                    headers=hdr,
                    json={
                        "expected_version": 1,
                        "rules": [{"source": "BrandA", "target": "品牌甲V2"}],
                    },
                )
                assert pub_rule.status_code == 200, pub_rule.text

                rs_run3 = client.post(
                    f"/api/v1/tenant/analysis/canvases/{c3_id}/execute",
                    headers=hdr,
                    json={"version": 1, "use_cache": True},
                )
                assert rs_run3.status_code == 200, rs_run3.text
                rs3_map = {n["node_id"]: n for n in rs_run3.json()["nodes"]}
                assert rs3_map["std"]["cache_hit"] is False
                assert rs3_map["sub"]["cache_hit"] is False

                # 子流程升级 v2 -> sub 缓存立即失效
                upd_sub = client.put(
                    f"/api/v1/tenant/analysis/subflows/{subflow_id}",
                    headers=hdr,
                    json={
                        "expected_version": 1,
                        "name": "R1子流程",
                        "description": "v2阈值调整",
                        "input_ports": [{"name": "in", "label": "输入", "node_id": "sub_flt", "port": "main"}],
                        "output_ports": [{"name": "out", "label": "输出", "node_id": "sub_flt", "port": "output"}],
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "sub_flt",
                                    "type": "filter",
                                    "config_version": 1,
                                    "config": {"column": "revenue", "op": "gt", "value": 100},
                                }
                            ],
                            "edges": [],
                        },
                    },
                )
                assert upd_sub.status_code == 200, upd_sub.text

                rs_run4 = client.post(
                    f"/api/v1/tenant/analysis/canvases/{c3_id}/execute",
                    headers=hdr,
                    json={"version": 1, "use_cache": True},
                )
                assert rs_run4.status_code == 200, rs_run4.text
                rs4_map = {n["node_id"]: n for n in rs_run4.json()["nodes"]}
                assert rs4_map["sub"]["cache_hit"] is False
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))
