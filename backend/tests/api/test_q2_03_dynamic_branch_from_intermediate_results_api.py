"""Q2-03（#378）TDD 验收测试：使用实际中间结果动态构建分析分支与受控统计发现。

严格使用真实 PG18 + FastAPI TestClient + 独立隔离分析进程 + `app.state.ai_inner_model_builder` 注入
`FunctionModel`，全程零真实外部 LLM 调用、零业务库触碰、零真实表头/列名/分组值外发：
1. 核心双对照（华东价格下降 vs 华南价格下降）：同一目标、同一核准模型决策函数仅凭受批准代号（D/N/F/M/V）
   编码的真实中间汇总数值，在对照集 A 上动态筛选/下钻「华东」、在对照集 B 上动态筛选/下钻「华南」；
2. 统计发现可信性：仅在隔离引擎真实执行成功且数值来源于本次执行时产出 `statistical_finding` +
   `execution_verified=True` + `evidence_node_id` + `scope_summary`，并支持个人草稿参数同步与 Undo 回退；
3. 反例 1（未执行/失败/取消绝不冒充统计发现 + schema 档位不外发执行指标）；
4. 反例 2（涉人小样本抑制零泄露 + 区域行级策略严控中间结果仅含授权区域）；
5. 反例 3（临时本地 Excel 零落盘红线与诚实未执行局限说明）。
"""

from __future__ import annotations

import asyncio
import base64
import json
import secrets
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import patch
from uuid import UUID, uuid4

import sqlalchemy as sa
from fastapi.testclient import TestClient
from pydantic import SecretStr
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.usage import RequestUsage

from app.ai.gateway import ResolvedModelTarget
from app.auth.guard import get_clock
from app.auth.permissions import (
    AI_ASSISTANT_USE,
    ANALYSIS_CANVAS_EXECUTE,
    ANALYSIS_CANVAS_READ,
    ANALYSIS_DATASET_READ,
)
from app.core.ai_deps import get_ai_inner_model_builder
from app.core.errors import AppError, ErrorCode
from app.core.secret_box import generate_encryption_key
from app.core.settings import AppEnv, Settings
from app.db.ai_enums import AiProviderCode, AiScene
from app.db.platform.ai import AiModel, AiPlatformSceneRoute
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.platform.tenants import Tenant
from app.main import create_app
from app.modules.analysis import autonomous_service
from app.tenancy import build_tenant_database_url, dispose_all_tenant_engines
from tests.ai_overrides import set_ai_override
from tests.api.test_ai_chat_confirmations_and_retention_api import _seed_ai_chat_route
from tests.api.test_analysis_chat import set_tenant_model_tier_grants
from tests.api.test_q2_01_autonomous_model_decision_api import _headers, _login_tenant
from tests.conftest import TEST_STORAGE_ROOT, temporary_platform_database
from tests.fixtures.permission_matrix_sample import build_golden_sample, cleanup_golden_sample
from tests.unit.test_phase3_extended_connectors_and_autonomous import _grant_tenant_role

_FORBIDDEN_RAW_TOKENS: tuple[str, ...] = (
    "华东",
    "华南",
    "华北",
    "region",
    "period",
    "store_id",
    "price",
    "2026-01",
    "2026-02",
    "采价合成",
    "门店报价",
    "研发部",
    "销售部",
    "department_name",
    "employee_no",
)


def _extract_autonomous_ctx_and_assert_clean_egress(
    messages: list[ModelMessage],
    info: AgentInfo,
    *,
    extra_forbidden: tuple[str, ...] = (),
) -> dict[str, Any]:
    """捕获网关实发给模型的全部文本与工具 Schema，严格断言零真实列名/表头/分组值/自由文本泄露。"""
    payload_blobs: list[str] = []
    ctx_obj: dict[str, Any] | None = None
    for msg in messages:
        for part in getattr(msg, "parts", ()):
            content = getattr(part, "content", None)
            if isinstance(content, str):
                payload_blobs.append(content)
                if content.startswith("[") and '"autonomous_context"' in content:
                    fragments = json.loads(content)
                    assert isinstance(fragments, list)
                    assert fragments
                    assert isinstance(fragments[0], dict)
                    ctx_obj = fragments[0]
    payload_blobs.extend(
        json.dumps(
            {
                "name": tool.name,
                "description": tool.description,
                "schema": tool.parameters_json_schema,
            },
            ensure_ascii=False,
        )
        for tool in (info.output_tools or ())
    )
    assert ctx_obj is not None, "未能从实发消息中提取 autonomous_context"
    combined = "\n".join(payload_blobs)
    for forbidden in (*_FORBIDDEN_RAW_TOKENS, *extra_forbidden):
        assert forbidden not in combined, f"检测到敏感明文「{forbidden}」泄露至模型外发报文"
    return ctx_obj


def _make_function_model(
    decide: Callable[[list[ModelMessage], AgentInfo], dict[str, Any]],
    *,
    in_tokens: int = 300,
    out_tokens: int = 120,
) -> FunctionModel:
    def _respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        decision = decide(messages, info)
        tools = list(info.output_tools or ())
        if tools:
            return ModelResponse(
                parts=[ToolCallPart(tool_name=tools[0].name, args=decision, tool_call_id="call_q2_03")],
                usage=RequestUsage(input_tokens=in_tokens, output_tokens=out_tokens),
            )
        return ModelResponse(
            parts=[TextPart(json.dumps(decision, ensure_ascii=False))],
            usage=RequestUsage(input_tokens=in_tokens, output_tokens=out_tokens),
        )

    return FunctionModel(_respond)


def _build_regional_price_csv(*, drop_region: str) -> str:
    """构造多区域多期门店采价合成数据：指定区域均价骤降 40%，其余区域平稳。"""
    rows = ["region,period,store_id,price"]
    prices: dict[str, tuple[list[float], list[float]]] = {
        "华东": ([24.0, 26.0], [24.2, 26.2]),
        "华南": ([23.0, 25.0], [23.2, 25.2]),
        "华北": ([22.0, 24.0], [22.1, 24.1]),
    }
    if drop_region == "华东":
        prices["华东"] = ([24.0, 26.0], [14.0, 16.0])  # 25.0 -> 15.0 (-40.0%)
    elif drop_region == "华南":
        prices["华南"] = ([23.0, 25.0], [13.4, 15.4])  # 24.0 -> 14.4 (-40.0%)
    else:
        raise ValueError(f"unsupported drop_region: {drop_region}")

    for region, (p1_vals, p2_vals) in prices.items():
        for idx, val in enumerate(p1_vals, 1):
            rows.append(f"{region},2026-01,{region}-S{idx},{val}")
        for idx, val in enumerate(p2_vals, 1):
            rows.append(f"{region},2026-02,{region}-S{idx},{val}")
    return "\n".join(rows) + "\n"


def _create_regional_file_canvas(
    client: TestClient,
    hdr: dict[str, str],
    *,
    name: str,
    csv_text: str,
    policies: list[dict[str, Any]],
) -> tuple[str, str]:
    ds_resp = client.post(
        "/api/v1/tenant/analysis/datasets/file",
        headers=hdr,
        json={
            "name": name,
            "original_filename": "regional_prices.csv",
            "batch_label": "双期采价",
            "xlsx": base64.b64encode(csv_text.encode("utf-8")).decode("ascii"),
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
    assert ds_resp.status_code == 200, ds_resp.text
    ds_id = str(ds_resp.json()["id"])

    pol_resp = client.put(
        f"/api/v1/tenant/analysis/datasets/{ds_id}/policies",
        headers=hdr,
        json={"version": 1, "policies": policies},
    )
    assert pol_resp.status_code == 200, pol_resp.text

    cv_resp = client.post(
        "/api/v1/tenant/analysis/canvases",
        headers=hdr,
        json={
            "name": f"{name}-画布",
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
    assert cv_resp.status_code == 200, cv_resp.text
    return ds_id, str(cv_resp.json()["id"])


def _make_test_settings(p_url: str, enc_key: str) -> Settings:
    return Settings(
        platform_database_url=SecretStr(p_url),
        token_signing_key=SecretStr(secrets.token_hex(32)),
        config_encryption_key=SecretStr(enc_key),
        app_env=AppEnv.TEST,
        file_storage_root=TEST_STORAGE_ROOT,
    )


async def _tenant_db_url(platform_url: str, tenant_id: UUID) -> str:
    engine = create_platform_engine(platform_url)
    factory = create_platform_session_factory(engine)
    try:
        async with factory() as ps:
            row = await ps.get(Tenant, tenant_id)
            assert row is not None
            return build_tenant_database_url(platform_url, row.database_name).render_as_string(hide_password=False)
    finally:
        await engine.dispose()


def test_q2_03_east_vs_south_price_drop_drives_dynamic_branch_with_zero_raw_egress(
    platform_admin_url: str,
) -> None:
    """核心双对照：同一目标与同一模型决策器仅读取批准代号编码的实测中间结果，分别下钻华东与华南。"""
    enc_key = generate_encryption_key()
    with temporary_platform_database(platform_admin_url) as (_db_name, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        try:
            tenant_a = sample.tenants["A"]
            settings = _make_test_settings(p_url, enc_key)
            app = create_app(settings=settings)
            with TestClient(app, base_url="https://testserver") as client:
                hdr = _headers(
                    _login_tenant(client, username=tenant_a.initial_admin_username, tenant_id=tenant_a.tenant_id)
                )
                me = client.get("/api/v1/session/me", headers=hdr).json()
                admin_emp_id = str(me["employee"]["employee_id"])

                model_id = asyncio.run(_seed_ai_chat_route(p_url, enc_key=enc_key))
                set_tenant_model_tier_grants(client, hdr, {model_id: "summary"})

                admin_policy = [
                    {
                        "grantee_type": "employee",
                        "grantee_id": admin_emp_id,
                        "effect": "allow",
                        "row_scope_mode": "all_rows",
                        "allowed_operations": ["read", "run", "edit"],
                        "model_access_level": "summary",
                    }
                ]
                _, canvas_east_id = _create_regional_file_canvas(
                    client,
                    hdr,
                    name="华东降价采价合成表",
                    csv_text=_build_regional_price_csv(drop_region="华东"),
                    policies=admin_policy,
                )
                _, canvas_south_id = _create_regional_file_canvas(
                    client,
                    hdr,
                    name="华南降价采价合成表",
                    csv_text=_build_regional_price_csv(drop_region="华南"),
                    policies=admin_policy,
                )

                captured_evidence_counts: list[int] = []

                def _evidence_driven_model(messages: list[ModelMessage], info: AgentInfo) -> dict[str, Any]:
                    """完全无硬编码区域名的通用证据驱动决策器：仅读 D/N/F/M/V 代号与实测数值。"""
                    ctx_obj = _extract_autonomous_ctx_and_assert_clean_egress(messages, info)
                    src = ctx_obj["sources"][0]
                    root_code: str = src["root"]
                    cols: dict[str, str] = src["columns"]
                    dim_codes = [c for c, r in cols.items() if r == "dimension"]
                    time_codes = [c for c, r in cols.items() if r == "time_dimension"]
                    measure_codes = [c for c, r in cols.items() if r == "measure"]
                    hinted_dims: list[str] = list(ctx_obj.get("hinted_dimensions") or ())
                    hinted_time: list[str] = list(ctx_obj.get("hinted_time_fields") or ())
                    hinted_measures: list[str] = list(ctx_obj.get("hinted_measures") or ())

                    region_col = next((c for c in hinted_dims if c in dim_codes), dim_codes[0])
                    period_col = hinted_time[0] if hinted_time else time_codes[0]
                    price_col = hinted_measures[0] if hinted_measures else measure_codes[0]

                    exec_ev: list[dict[str, Any]] = list(ctx_obj.get("execution_evidence") or ())
                    captured_evidence_counts.append(len(exec_ev))
                    done_actions = [st["action_kind"] for st in ctx_obj.get("completed_steps") or ()]

                    # 第 1 步：尚无已执行汇总 -> 先按 region + period 求 price 均价
                    if "add_summary" not in done_actions:
                        return {
                            "action_kind": "add_summary",
                            "source_node": root_code,
                            "group_by": [region_col, period_col],
                            "measure_columns": [price_col],
                            "agg_op": "avg",
                            "rationale": f"先按 {region_col}、{period_col} 计算 {price_col} 均价以获取各区域实测变化。",
                        }

                    # 第 2 步：读取真实中间执行结果，计算各区域跨期跌幅并锁定最大下跌区域 V 代号
                    if "add_filter" not in done_actions:
                        agg_ev = next(ev for ev in exec_ev if ev["node_kind"] == "aggregate")
                        by_region: dict[str, list[tuple[str, float]]] = {}
                        for grp in agg_ev["groups"]:
                            kv = grp["key_values"]
                            r_code = kv[region_col]
                            p_code = kv[period_col]
                            m_val = float(next(iter(grp["metrics"].values())))
                            by_region.setdefault(r_code, []).append((p_code, m_val))
                        assert len(by_region) == 3, f"应观察到 3 个区域的真实中间汇总，实际={by_region}"

                        worst_vcode: str | None = None
                        worst_delta_ratio = 0.0
                        for r_code, series in by_region.items():
                            # 按指标两期变动比计算下降幅度（两期按期次顺序）
                            series_sorted = sorted(series, key=lambda pair: pair[0])
                            first_val = series_sorted[0][1]
                            last_val = series_sorted[-1][1]
                            ratio = (last_val - first_val) / first_val
                            if ratio < worst_delta_ratio:
                                worst_delta_ratio = ratio
                                worst_vcode = r_code
                        assert worst_vcode is not None
                        assert worst_delta_ratio < -0.25
                        return {
                            "action_kind": "add_filter",
                            "source_node": root_code,
                            "filter_column": region_col,
                            "filter_op": "eq",
                            "filter_value_code": worst_vcode,
                            "rationale": (
                                f"实测中间汇总显示 {region_col}={worst_vcode} 均价显著下滑"
                                f"（变化率 {worst_delta_ratio * 100:.1f}%），动态构建该区域下钻筛选分支。"
                            ),
                        }

                    # 第 3 步：在新建的筛选节点下游追加汇总下钻（按 period 求均价），验证过滤后分支真实执行
                    flt_node = next(n for n in reversed(ctx_obj["nodes"]) if n["kind"] == "filter")
                    return {
                        "action_kind": "add_summary",
                        "source_node": flt_node["code"],
                        "group_by": [period_col],
                        "measure_columns": [price_col],
                        "agg_op": "avg",
                        "rationale": f"在已筛选分支 {flt_node['code']} 上按 {period_col} 复核 {price_col} 均价走势。",
                    }

                set_ai_override(
                    app,
                    get_ai_inner_model_builder,
                    lambda _t, _to: (_make_function_model(_evidence_driven_model), None),
                )

                shared_goal = "按 region 和 period 分析 price 均价变动，定位显著下降区域并下钻分析异常"

                def _run_three_steps(canvas_id: str) -> tuple[str, dict[str, Any], dict[str, Any], dict[str, Any]]:
                    start_r = client.post(
                        "/api/v1/tenant/analysis/autonomous/tasks",
                        headers=hdr,
                        json={"canvas_id": canvas_id, "goal": shared_goal, "max_steps": 5},
                    )
                    assert start_r.status_code == 200, start_r.text
                    tid = str(start_r.json()["id"])
                    r1 = client.post(f"/api/v1/tenant/analysis/autonomous/tasks/{tid}/step", headers=hdr, json={})
                    assert r1.status_code == 200, r1.text
                    r2 = client.post(f"/api/v1/tenant/analysis/autonomous/tasks/{tid}/step", headers=hdr, json={})
                    assert r2.status_code == 200, r2.text
                    r3 = client.post(f"/api/v1/tenant/analysis/autonomous/tasks/{tid}/step", headers=hdr, json={})
                    assert r3.status_code == 200, r3.text
                    return tid, r1.json(), r2.json(), r3.json()

                task_east_id, e1, e2, e3 = _run_three_steps(canvas_east_id)
                _task_south_id, _s1, s2, s3 = _run_three_steps(canvas_south_id)

                # Step 1 必须在隔离引擎真实执行并产出经验证的 statistical_finding
                assert e1["nodes_executed"] is True
                assert e1["steps"][0]["nodes_executed"] is True
                assert e1["steps"][0]["execution_status"] == "executed"
                assert e1["steps"][0]["execution_run_id"] is not None
                assert e1["steps"][0]["execution_summary"]
                e1_stat = [f for f in e1["findings"] if f["category"] == "statistical_finding"]
                assert len(e1_stat) >= 1
                assert all(f["execution_verified"] is True and f["evidence_node_id"] for f in e1_stat)
                assert all(f.get("scope_summary") for f in e1_stat)
                assert "15" in e1_stat[0]["detail"]
                assert "华东" in e1_stat[0]["detail"]

                # Step 2 必须根据真实中间结果在对照集 A 选择「华东」、在对照集 B 选择「华南」
                e2_step = e2["steps"][-1]
                s2_step = s2["steps"][-1]
                assert e2_step["action_kind"] == "add_filter"
                assert s2_step["action_kind"] == "add_filter"
                assert e2_step["nodes_executed"] is True
                assert s2_step["nodes_executed"] is True
                assert e2_step["evidence_json"]["bound_filter"]["column"] == "region"
                assert e2_step["evidence_json"]["bound_filter"]["value"] == "华东"
                assert s2_step["evidence_json"]["bound_filter"]["column"] == "region"
                assert s2_step["evidence_json"]["bound_filter"]["value"] == "华南"
                assert "华东" in (e2_step["decision_rationale"] or "")
                assert "华南" in (s2_step["decision_rationale"] or "")

                # FilterNode 严格遵守引擎文本条件运行时参数契约（绝不硬编码文本字面值到 config.value）
                e_flt = next(n for n in e2["working_plan_json"]["nodes"] if n["type"] == "filter")
                s_flt = next(n for n in s2["working_plan_json"]["nodes"] if n["type"] == "filter")
                assert e_flt["config"].get("parameter") == "auto_param_s2"
                assert e_flt["config"].get("value") is None
                assert s_flt["config"].get("parameter") == "auto_param_s2"
                assert s_flt["config"].get("value") is None

                # Step 3 在筛选分支下游执行汇总，仅包含目标区域的 2 期均值（华东 25/15 vs 华南 24/14.4）
                e3_step = e3["steps"][-1]
                s3_step = s3["steps"][-1]
                assert e3_step["nodes_executed"] is True
                assert s3_step["nodes_executed"] is True
                e3_groups = e3_step["evidence_json"]["execution_summary"]["group_rows"]
                s3_groups = s3_step["evidence_json"]["execution_summary"]["group_rows"]
                assert len(e3_groups) == 2
                assert len(s3_groups) == 2
                e3_vals = sorted(float(next(iter(g["metrics"].values()))) for g in e3_groups)
                s3_vals = sorted(float(next(iter(g["metrics"].values()))) for g in s3_groups)
                assert e3_vals == [15.0, 25.0]
                assert s3_vals == [14.4, 24.0]

                # 首次步进无中间证据（0），后续步进已接收真实编码后的中间证据（>=1）
                assert captured_evidence_counts[0] == 0
                assert captured_evidence_counts[1] >= 1
                assert captured_evidence_counts[4] >= 1

                # 写入个人草稿时同步带上运行参数声明，且正式画布保持原样
                apply_r = client.post(
                    f"/api/v1/tenant/analysis/autonomous/tasks/{task_east_id}/apply-draft",
                    headers=hdr,
                    json={"expected_canvas_version": 1},
                )
                assert apply_r.status_code == 200, apply_r.text
                draft_r = client.get(
                    "/api/v1/tenant/analysis/draft",
                    headers=hdr,
                    params={"canvas_id": canvas_east_id},
                )
                assert draft_r.status_code == 200, draft_r.text
                draft_params = draft_r.json()["draft"]["parameters"]
                assert any(p["name"] == "auto_param_s2" and p["kind"] == "dimension" for p in draft_params)

                # 全部撤销后 task.nodes_executed 必须准确回落为 False 且无残留统计发现
                for _ in range(3):
                    u = client.post(f"/api/v1/tenant/analysis/autonomous/tasks/{task_east_id}/undo", headers=hdr)
                    assert u.status_code == 200, u.text
                after_undo = client.get(f"/api/v1/tenant/analysis/autonomous/tasks/{task_east_id}", headers=hdr).json()
                assert after_undo["nodes_executed"] is False
                assert after_undo["findings"] == []
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_q2_03_counterexamples_unexecuted_failed_cancelled_and_schema_ceiling(
    platform_admin_url: str,
) -> None:
    """反例 1 + schema 档位边界：未执行/失败/取消绝不产出 statistical_finding，schema 档位绝不外发中间指标。"""
    enc_key = generate_encryption_key()
    with temporary_platform_database(platform_admin_url) as (_db_name, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        try:
            tenant_a = sample.tenants["A"]
            settings = _make_test_settings(p_url, enc_key)
            app = create_app(settings=settings)
            with TestClient(app, base_url="https://testserver") as client:
                hdr = _headers(
                    _login_tenant(client, username=tenant_a.initial_admin_username, tenant_id=tenant_a.tenant_id)
                )
                admin_emp_id = str(client.get("/api/v1/session/me", headers=hdr).json()["employee"]["employee_id"])
                model_id = asyncio.run(_seed_ai_chat_route(p_url, enc_key=enc_key))
                set_tenant_model_tier_grants(client, hdr, {model_id: "summary"})

                _, canvas_id = _create_regional_file_canvas(
                    client,
                    hdr,
                    name="反例1测试集",
                    csv_text=_build_regional_price_csv(drop_region="华东"),
                    policies=[
                        {
                            "grantee_type": "employee",
                            "grantee_id": admin_emp_id,
                            "effect": "allow",
                            "row_scope_mode": "all_rows",
                            "allowed_operations": ["read", "run", "edit"],
                            "model_access_level": "summary",
                        }
                    ],
                )

                # 1A. profile_schema 仅结构盘点：nodes_executed=False 且 0 条 statistical_finding
                def _profile_then_summary(messages: list[ModelMessage], info: AgentInfo) -> dict[str, Any]:
                    ctx_obj = _extract_autonomous_ctx_and_assert_clean_egress(messages, info)
                    src = ctx_obj["sources"][0]
                    cols = src["columns"]
                    dim = next(c for c, r in cols.items() if r == "dimension")
                    meas = next(c for c, r in cols.items() if r == "measure")
                    req = ctx_obj.get("requested_action")
                    if req == "profile_schema":
                        return {"action_kind": "profile_schema", "rationale": "先盘点结构。"}
                    return {
                        "action_kind": "add_summary",
                        "source_node": src["root"],
                        "group_by": [dim],
                        "measure_columns": [meas],
                        "agg_op": "avg",
                        "rationale": f"按 {dim} 汇总 {meas} 均价。",
                    }

                set_ai_override(
                    app, get_ai_inner_model_builder, lambda _t, _to: (_make_function_model(_profile_then_summary), None)
                )
                tid = str(
                    client.post(
                        "/api/v1/tenant/analysis/autonomous/tasks",
                        headers=hdr,
                        json={"canvas_id": canvas_id, "goal": "按 region 分析 price 均价", "max_steps": 5},
                    ).json()["id"]
                )

                r_prof = client.post(
                    f"/api/v1/tenant/analysis/autonomous/tasks/{tid}/step",
                    headers=hdr,
                    json={"action_kind": "profile_schema"},
                )
                assert r_prof.status_code == 200, r_prof.text
                assert r_prof.json()["nodes_executed"] is False
                assert r_prof.json()["steps"][-1]["nodes_executed"] is False
                assert r_prof.json()["steps"][-1]["execution_status"] == "plan_only_unexecuted"
                assert all(
                    f["category"] != "statistical_finding" and f["execution_verified"] is False
                    for f in r_prof.json()["findings"]
                )

                # 1B. 隔离执行被取消 -> nodes_executed=False, execution_status="cancelled", 0 条 statistical_finding
                async def _raise_cancelled(*_args: object, **_kwargs: object) -> object:
                    raise AppError(ErrorCode.ANALYSIS_CANCELLED, "已取消分析")

                with patch.object(autonomous_service, "evaluate", side_effect=_raise_cancelled):
                    r_cancel = client.post(
                        f"/api/v1/tenant/analysis/autonomous/tasks/{tid}/step",
                        headers=hdr,
                        json={},
                    )
                assert r_cancel.status_code == 200, r_cancel.text
                st_cancel = r_cancel.json()["steps"][-1]
                assert st_cancel["nodes_executed"] is False
                assert st_cancel["execution_status"] == "cancelled"
                assert st_cancel["tokens_used"] == 420
                assert r_cancel.json()["nodes_executed"] is False
                assert all(
                    f["category"] != "statistical_finding" and f["execution_verified"] is False
                    for f in r_cancel.json()["findings"]
                )
                assert any(f["category"] == "limitation" and "取消" in f["detail"] for f in r_cancel.json()["findings"])

                # 1C. 隔离执行超时失败 -> nodes_executed=False, execution_status="failed", 0 条 statistical_finding
                async def _raise_timeout(*_args: object, **_kwargs: object) -> object:
                    raise AppError(ErrorCode.ANALYSIS_TIMEOUT, "分析运行超时")

                with patch.object(autonomous_service, "evaluate", side_effect=_raise_timeout):
                    r_fail = client.post(
                        f"/api/v1/tenant/analysis/autonomous/tasks/{tid}/step",
                        headers=hdr,
                        json={},
                    )
                assert r_fail.status_code == 200, r_fail.text
                st_fail = r_fail.json()["steps"][-1]
                assert st_fail["nodes_executed"] is False
                assert st_fail["execution_status"] == "failed"
                assert r_fail.json()["nodes_executed"] is False
                assert all(
                    f["category"] != "statistical_finding" and f["execution_verified"] is False
                    for f in r_fail.json()["findings"]
                )

                # 1D. 模型授权降档至 schema：本地仍可执行并向人展示统计发现，但下一步严禁向模型外发任何执行指标
                set_tenant_model_tier_grants(client, hdr, {model_id: "schema"})
                schema_seen_ev: list[list[Any]] = []

                def _schema_probe(messages: list[ModelMessage], info: AgentInfo) -> dict[str, Any]:
                    ctx_obj = _extract_autonomous_ctx_and_assert_clean_egress(messages, info)
                    schema_seen_ev.append(list(ctx_obj.get("execution_evidence") or ()))
                    src = ctx_obj["sources"][0]
                    cols = src["columns"]
                    dim = next(c for c, r in cols.items() if r == "dimension")
                    meas = next(c for c, r in cols.items() if r == "measure")
                    if not ctx_obj.get("completed_steps"):
                        return {
                            "action_kind": "add_summary",
                            "source_node": src["root"],
                            "group_by": [dim],
                            "measure_columns": [meas],
                            "agg_op": "avg",
                            "rationale": f"按 {dim} 汇总 {meas} 均价。",
                        }
                    return {"action_kind": "complete", "rationale": "schema 档位仅完成结构规划。"}

                set_ai_override(
                    app, get_ai_inner_model_builder, lambda _t, _to: (_make_function_model(_schema_probe), None)
                )
                tid_schema = str(
                    client.post(
                        "/api/v1/tenant/analysis/autonomous/tasks",
                        headers=hdr,
                        json={"canvas_id": canvas_id, "goal": "按 region 分析 price 均价", "max_steps": 3},
                    ).json()["id"]
                )
                rs1 = client.post(f"/api/v1/tenant/analysis/autonomous/tasks/{tid_schema}/step", headers=hdr, json={})
                assert rs1.status_code == 200, rs1.text
                assert rs1.json()["steps"][-1]["nodes_executed"] is True
                rs2 = client.post(f"/api/v1/tenant/analysis/autonomous/tasks/{tid_schema}/step", headers=hdr, json={})
                assert rs2.status_code == 200, rs2.text
                assert schema_seen_ev == [[], []], "schema 档位绝不得向模型外发 execution_evidence"
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_q2_03_counterexample_person_small_sample_suppression_and_region_row_scope(
    platform_admin_url: str,
) -> None:
    """反例 2：涉人小样本抑制零泄露 + 区域行级策略用户中间结果严禁含未授权区域。"""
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
                member_hdr = _headers(_login_tenant(client, username=member.username, tenant_id=tenant_a.tenant_id))
                admin_me = client.get("/api/v1/session/me", headers=admin_hdr).json()
                member_me = client.get("/api/v1/session/me", headers=member_hdr).json()
                admin_emp_id = str(admin_me["employee"]["employee_id"])
                member_emp_id = str(member_me["employee"]["employee_id"])

                model_id = asyncio.run(_seed_ai_chat_route(p_url, enc_key=enc_key))
                set_tenant_model_tier_grants(client, admin_hdr, {model_id: "summary"})

                # --- 2A. 涉人内置员工数据集：小样本阈值（默认 5 人）触发抑制，严禁泄露被抑制数值与个人明细 ---
                emp_ds = client.post(
                    "/api/v1/tenant/analysis/datasets",
                    headers=admin_hdr,
                    json={"name": "涉人员工视图", "definition": {"kind": "employees"}},
                )
                assert emp_ds.status_code == 200, emp_ds.text
                emp_ds_id = str(emp_ds.json()["id"])
                emp_cv = client.post(
                    "/api/v1/tenant/analysis/canvases",
                    headers=admin_hdr,
                    json={
                        "name": "涉人小样本保护画布",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "src_emp",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": emp_ds_id},
                                }
                            ],
                            "edges": [],
                        },
                    },
                )
                assert emp_cv.status_code == 200, emp_cv.text
                emp_cv_id = str(emp_cv.json()["id"])

                emp_seen_ev: list[list[dict[str, Any]]] = []

                def _emp_decide(messages: list[ModelMessage], info: AgentInfo) -> dict[str, Any]:
                    ctx_obj = _extract_autonomous_ctx_and_assert_clean_egress(messages, info)
                    emp_seen_ev.append(list(ctx_obj.get("execution_evidence") or ()))
                    src = ctx_obj["sources"][0]
                    dim = next(iter(src["columns"]))
                    if not ctx_obj.get("completed_steps"):
                        return {
                            "action_kind": "add_summary",
                            "source_node": src["root"],
                            "group_by": [dim],
                            "agg_op": "distinct_person",
                            "rationale": f"按 {dim} 进行涉人去重保护汇总。",
                        }
                    return {"action_kind": "complete", "rationale": "核查完成。"}

                set_ai_override(
                    app, get_ai_inner_model_builder, lambda _t, _to: (_make_function_model(_emp_decide), None)
                )
                emp_tid = str(
                    client.post(
                        "/api/v1/tenant/analysis/autonomous/tasks",
                        headers=admin_hdr,
                        json={"canvas_id": emp_cv_id, "goal": "按 department_name 统计人数", "max_steps": 3},
                    ).json()["id"]
                )
                er1 = client.post(
                    f"/api/v1/tenant/analysis/autonomous/tasks/{emp_tid}/step", headers=admin_hdr, json={}
                )
                assert er1.status_code == 200, er1.text
                er1_body = er1.json()
                assert er1_body["steps"][0]["nodes_executed"] is True
                exec_sum = er1_body["steps"][0]["evidence_json"]["execution_summary"]
                assert exec_sum["suppressed"] is True
                assert exec_sum["small_groups"] >= 1
                assert exec_sum["group_rows"] == []
                # 全部受抑制时不得产出带被抑制数值的 statistical_finding，仅诚实记录小样本保护局限
                assert all(f["category"] != "statistical_finding" for f in er1_body["findings"])
                assert any(f["category"] == "limitation" and "小样本" in f["detail"] for f in er1_body["findings"])

                er2 = client.post(
                    f"/api/v1/tenant/analysis/autonomous/tasks/{emp_tid}/step", headers=admin_hdr, json={}
                )
                assert er2.status_code == 200, er2.text
                # 若外发了受抑制汇总摘要，groups 必须为空列表，严禁包含任何被抑制分组数值或人员明细
                for ev in emp_seen_ev[-1]:
                    assert ev["suppressed"] is True
                    assert ev["groups"] == []

                # --- 2B. 区域受限用户（row_scope_mode=business_key 仅限「华东」）：严禁泄露「华南」「华北」 ---
                # 给普通成员配置数据集行范围仅限华东 + 授予画布读权（经项目成员）
                proj_r = client.post(
                    "/api/v1/tenant/analysis/projects",
                    headers=admin_hdr,
                    json={
                        "name": "华东区域受限探索项目",
                        "members": [
                            {"grantee_type": "employee", "grantee_id": member_emp_id, "role": "analyst"},
                        ],
                    },
                )
                assert proj_r.status_code == 200, proj_r.text
                project_id = str(proj_r.json()["id"])

                scoped_ds_r = client.post(
                    "/api/v1/tenant/analysis/datasets/file",
                    headers=admin_hdr,
                    json={
                        "name": "多区域行级受控采价表",
                        "project_id": project_id,
                        "original_filename": "scoped_prices.csv",
                        "batch_label": "首批",
                        "xlsx": base64.b64encode(_build_regional_price_csv(drop_region="华南").encode("utf-8")).decode(
                            "ascii"
                        ),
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
                assert scoped_ds_r.status_code == 200, scoped_ds_r.text
                scoped_ds_id = str(scoped_ds_r.json()["id"])
                pol_r = client.put(
                    f"/api/v1/tenant/analysis/datasets/{scoped_ds_id}/policies",
                    headers=admin_hdr,
                    json={
                        "version": 1,
                        "policies": [
                            {
                                "project_id": project_id,
                                "grantee_type": "employee",
                                "grantee_id": admin_emp_id,
                                "effect": "allow",
                                "row_scope_mode": "all_rows",
                                "allowed_operations": ["read", "run", "edit"],
                                "model_access_level": "summary",
                            },
                            {
                                "project_id": project_id,
                                "grantee_type": "employee",
                                "grantee_id": member_emp_id,
                                "effect": "allow",
                                "row_scope_mode": "business_key",
                                "row_scope_config": {"column": "region", "values": ["华东"]},
                                "allowed_operations": ["read", "run"],
                                "model_access_level": "summary",
                            },
                        ],
                    },
                )
                assert pol_r.status_code == 200, pol_r.text

                scoped_cv_r = client.post(
                    "/api/v1/tenant/analysis/canvases",
                    headers=admin_hdr,
                    json={
                        "name": "华东区域受控画布",
                        "project_id": project_id,
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "src",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": scoped_ds_id},
                                }
                            ],
                            "edges": [],
                        },
                    },
                )
                assert scoped_cv_r.status_code == 200, scoped_cv_r.text
                scoped_cv_id = str(scoped_cv_r.json()["id"])

                scoped_seen_groups: list[list[dict[str, Any]]] = []

                def _scoped_decide(messages: list[ModelMessage], info: AgentInfo) -> dict[str, Any]:
                    ctx_obj = _extract_autonomous_ctx_and_assert_clean_egress(messages, info)
                    ev = ctx_obj.get("execution_evidence") or []
                    if ev:
                        scoped_seen_groups.append(list(ev[0].get("groups") or ()))
                    src = ctx_obj["sources"][0]
                    cols = src["columns"]
                    dim = next(c for c, r in cols.items() if r == "dimension")
                    meas = next(c for c, r in cols.items() if r == "measure")
                    if not ctx_obj.get("completed_steps"):
                        return {
                            "action_kind": "add_summary",
                            "source_node": src["root"],
                            "group_by": [dim],
                            "measure_columns": [meas],
                            "agg_op": "avg",
                            "rationale": f"按 {dim} 计算 {meas} 均价。",
                        }
                    return {"action_kind": "complete", "rationale": "区域受限汇总核查完成。"}

                set_ai_override(
                    app, get_ai_inner_model_builder, lambda _t, _to: (_make_function_model(_scoped_decide), None)
                )
                scoped_tid = str(
                    client.post(
                        "/api/v1/tenant/analysis/autonomous/tasks",
                        headers=member_hdr,
                        json={"canvas_id": scoped_cv_id, "goal": "按 region 分析 price 均价", "max_steps": 3},
                    ).json()["id"]
                )
                sr1 = client.post(
                    f"/api/v1/tenant/analysis/autonomous/tasks/{scoped_tid}/step", headers=member_hdr, json={}
                )
                assert sr1.status_code == 200, sr1.text
                sr1_body = sr1.json()
                assert sr1_body["steps"][0]["nodes_executed"] is True
                rows_seen = sr1_body["steps"][0]["evidence_json"]["execution_summary"]["group_rows"]
                assert len(rows_seen) == 1
                assert rows_seen[0]["keys"]["region"] == "华东"
                body_dump = json.dumps(sr1_body, ensure_ascii=False)
                assert "华南" not in body_dump
                assert "华北" not in body_dump

                sr2 = client.post(
                    f"/api/v1/tenant/analysis/autonomous/tasks/{scoped_tid}/step", headers=member_hdr, json={}
                )
                assert sr2.status_code == 200, sr2.text
                assert len(scoped_seen_groups) == 1
                assert len(scoped_seen_groups[0]) == 1
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_q2_03_counterexample_temp_excel_zero_disk_write(
    platform_admin_url: str,
) -> None:
    """反例 3（临时文件零落盘红线）：含未持久化 ExcelNode 的画布绝不落盘、绝不伪造执行、诚实标注未执行局限。"""
    enc_key = generate_encryption_key()
    with temporary_platform_database(platform_admin_url) as (_db_name, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        try:
            tenant_a = sample.tenants["A"]
            settings = _make_test_settings(p_url, enc_key)
            app = create_app(settings=settings)
            with TestClient(app, base_url="https://testserver") as client:
                hdr = _headers(
                    _login_tenant(client, username=tenant_a.initial_admin_username, tenant_id=tenant_a.tenant_id)
                )
                model_id = asyncio.run(_seed_ai_chat_route(p_url, enc_key=enc_key))
                set_tenant_model_tier_grants(client, hdr, {model_id: "summary"})

                excel_cv = client.post(
                    "/api/v1/tenant/analysis/canvases",
                    headers=hdr,
                    json={
                        "name": "临时本地表格零落盘画布",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "xls_1",
                                    "type": "excel",
                                    "label": "本地临时报价表",
                                    "config_version": 1,
                                    "config": {"columns": {"region": "dimension", "price": "measure"}},
                                }
                            ],
                            "edges": [],
                        },
                    },
                )
                assert excel_cv.status_code == 200, excel_cv.text
                excel_cv_id = str(excel_cv.json()["id"])

                def _excel_decide(messages: list[ModelMessage], info: AgentInfo) -> dict[str, Any]:
                    ctx_obj = _extract_autonomous_ctx_and_assert_clean_egress(
                        messages, info, extra_forbidden=("本地临时报价表",)
                    )
                    src = ctx_obj["sources"][0]
                    cols = src["columns"]
                    dim = next(c for c, r in cols.items() if r == "dimension")
                    meas = next(c for c, r in cols.items() if r == "measure")
                    return {
                        "action_kind": "add_summary",
                        "source_node": src["root"],
                        "group_by": [dim],
                        "measure_columns": [meas],
                        "agg_op": "avg",
                        "rationale": f"配置按 {dim} 汇总 {meas} 均价的节点。",
                    }

                set_ai_override(
                    app, get_ai_inner_model_builder, lambda _t, _to: (_make_function_model(_excel_decide), None)
                )

                tid = str(
                    client.post(
                        "/api/v1/tenant/analysis/autonomous/tasks",
                        headers=hdr,
                        json={"canvas_id": excel_cv_id, "goal": "按 region 汇总 price 均价", "max_steps": 2},
                    ).json()["id"]
                )

                storage_root = Path(TEST_STORAGE_ROOT)
                files_before = (
                    {str(p) for p in storage_root.rglob("*") if p.is_file()} if storage_root.exists() else set()
                )

                r1 = client.post(f"/api/v1/tenant/analysis/autonomous/tasks/{tid}/step", headers=hdr, json={})
                assert r1.status_code == 200, r1.text
                body = r1.json()
                assert body["nodes_executed"] is False
                assert body["steps"][0]["nodes_executed"] is False
                assert body["steps"][0]["execution_status"] == "skipped_temp_excel_no_runtime_input"
                assert all(
                    f["category"] != "statistical_finding" and f["execution_verified"] is False
                    for f in body["findings"]
                )
                assert any(
                    f["category"] == "limitation" and ("临时" in f["detail"] or "零落盘" in f["detail"])
                    for f in body["findings"]
                )

                files_after = (
                    {str(p) for p in storage_root.rglob("*") if p.is_file()} if storage_root.exists() else set()
                )
                assert files_after == files_before, f"临时本地表格严禁落盘，却新增了文件：{files_after - files_before}"
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_q2_03_cross_step_evidence_invalidated_on_auth_version_ttl_and_toctou(
    platform_admin_url: str,
) -> None:
    """高风险授权与数据版本失效验证：上一步隔离执行结果在以下任意变化后必须在下一步立即失效且不越权回读：
    1. 数据集行级策略收窄（ALL_ROWS -> 仅限「华东」）：GET 回读脱敏清除「华南/华北」，下一步模型
       收到的 execution_evidence 为空；
    2. 持久文件数据集追加新批次（version / input_version 升级）：旧版本中间结果在下一步立即失效，
       仅新版本重算结果可进入后续上下文；
    3. 中间结果超过 5 分钟 TTL：下一步立即失效（execution_evidence 为空）；
    4. 步骤执行期间发生并发数据版本变更（Phase 1/2.5 -> Phase 3 TOCTOU）：提交前以 409
       execution_context_stale 拒绝落盘；
    5. 项目成员降级为 viewer（撤销 run 权限）：回读隐去原执行数值，下一步不再复用旧结果且跳过隔离执行
       （skipped_no_execute_permission）。
    """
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
            now_holder = [datetime.now(UTC)]
            app.dependency_overrides[get_clock] = lambda: lambda: now_holder[0]
            with TestClient(app, base_url="https://testserver") as client:
                admin_hdr = _headers(
                    _login_tenant(client, username=tenant_a.initial_admin_username, tenant_id=tenant_a.tenant_id)
                )
                admin_me = client.get("/api/v1/session/me", headers=admin_hdr).json()
                admin_emp_id = str(admin_me["employee"]["employee_id"])
                member_hdr = _headers(_login_tenant(client, username=member.username, tenant_id=tenant_a.tenant_id))
                member_emp_id = str(member_emp_uuid)

                model_id = asyncio.run(_seed_ai_chat_route(p_url, enc_key=enc_key))
                set_tenant_model_tier_grants(client, admin_hdr, {model_id: "summary"})

                proj_r = client.post(
                    "/api/v1/tenant/analysis/projects",
                    headers=admin_hdr,
                    json={
                        "name": "跨步失效验证项目",
                        "members": [
                            {"grantee_type": "employee", "grantee_id": member_emp_id, "role": "analyst"},
                        ],
                    },
                )
                assert proj_r.status_code == 200, proj_r.text
                project_id = str(proj_r.json()["id"])

                ds_r = client.post(
                    "/api/v1/tenant/analysis/datasets/file",
                    headers=admin_hdr,
                    json={
                        "name": "跨步版本与策略采价表",
                        "project_id": project_id,
                        "original_filename": "batch1.csv",
                        "batch_label": "第一批",
                        "xlsx": base64.b64encode(_build_regional_price_csv(drop_region="华东").encode("utf-8")).decode(
                            "ascii"
                        ),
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
                ds_ver = int(ds_r.json()["version"])

                # 初始授权：member 具备 ALL_ROWS + read/run + summary 档位
                pol_init = client.put(
                    f"/api/v1/tenant/analysis/datasets/{ds_id}/policies",
                    headers=admin_hdr,
                    json={
                        "version": ds_ver,
                        "policies": [
                            {
                                "project_id": project_id,
                                "grantee_type": "employee",
                                "grantee_id": admin_emp_id,
                                "effect": "allow",
                                "row_scope_mode": "all_rows",
                                "allowed_operations": ["read", "run", "edit"],
                                "model_access_level": "summary",
                            },
                            {
                                "project_id": project_id,
                                "grantee_type": "employee",
                                "grantee_id": member_emp_id,
                                "effect": "allow",
                                "row_scope_mode": "all_rows",
                                "allowed_operations": ["read", "run"],
                                "model_access_level": "summary",
                            },
                        ],
                    },
                )
                assert pol_init.status_code == 200, pol_init.text

                cv_r = client.post(
                    "/api/v1/tenant/analysis/canvases",
                    headers=admin_hdr,
                    json={
                        "name": "跨步失效验证画布",
                        "project_id": project_id,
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
                cv_id = str(cv_r.json()["id"])

                seen_evidence_by_call: list[list[dict[str, Any]]] = []
                in_flight_hook: list[Callable[[], None] | None] = [None]

                def _summary_or_complete_decide(messages: list[ModelMessage], info: AgentInfo) -> dict[str, Any]:
                    ctx_obj = _extract_autonomous_ctx_and_assert_clean_egress(messages, info)
                    seen_evidence_by_call.append(list(ctx_obj.get("execution_evidence") or ()))
                    if in_flight_hook[0] is not None:
                        hook = in_flight_hook[0]
                        in_flight_hook[0] = None
                        hook()
                    src = ctx_obj["sources"][0]
                    cols = src["columns"]
                    dim = next(c for c, r in cols.items() if r == "dimension")
                    meas = next(c for c, r in cols.items() if r == "measure")
                    return {
                        "action_kind": "add_summary",
                        "source_node": src["root"],
                        "group_by": [dim],
                        "measure_columns": [meas],
                        "agg_op": "avg",
                        "rationale": f"按 {dim} 计算 {meas} 均价。",
                    }

                set_ai_override(
                    app,
                    get_ai_inner_model_builder,
                    lambda _t, _to: (
                        _make_function_model(_summary_or_complete_decide),
                        None,
                    ),
                )

                # --- 场景 1：行级策略收窄（ALL_ROWS -> 仅「华东」） ---
                t1 = str(
                    client.post(
                        "/api/v1/tenant/analysis/autonomous/tasks",
                        headers=member_hdr,
                        json={"canvas_id": cv_id, "goal": "按 region 分析 price 均价", "max_steps": 6},
                    ).json()["id"]
                )
                r1 = client.post(f"/api/v1/tenant/analysis/autonomous/tasks/{t1}/step", headers=member_hdr, json={})
                assert r1.status_code == 200, r1.text
                assert r1.json()["steps"][0]["nodes_executed"] is True
                assert "华南" in json.dumps(r1.json(), ensure_ascii=False)

                def _current_ds_version() -> int:
                    ds_list = client.get(
                        "/api/v1/tenant/analysis/datasets",
                        headers=admin_hdr,
                        params={"project_id": project_id},
                    )
                    assert ds_list.status_code == 200, ds_list.text
                    for item in ds_list.json()["items"]:
                        if str(item["id"]) == ds_id:
                            return int(item["version"])
                    raise AssertionError(f"未找到数据集 {ds_id}")

                # 管理员收窄 member 策略至仅限「华东」
                pol_narrow = client.put(
                    f"/api/v1/tenant/analysis/datasets/{ds_id}/policies",
                    headers=admin_hdr,
                    json={
                        "version": _current_ds_version(),
                        "policies": [
                            {
                                "project_id": project_id,
                                "grantee_type": "employee",
                                "grantee_id": admin_emp_id,
                                "effect": "allow",
                                "row_scope_mode": "all_rows",
                                "allowed_operations": ["read", "run", "edit"],
                                "model_access_level": "summary",
                            },
                            {
                                "project_id": project_id,
                                "grantee_type": "employee",
                                "grantee_id": member_emp_id,
                                "effect": "allow",
                                "row_scope_mode": "business_key",
                                "row_scope_config": {"column": "region", "values": ["华东"]},
                                "allowed_operations": ["read", "run"],
                                "model_access_level": "summary",
                            },
                        ],
                    },
                )
                assert pol_narrow.status_code == 200, pol_narrow.text

                # 回读 GET 不得暴露已撤权区域「华南」「华北」
                get_after_narrow = client.get(f"/api/v1/tenant/analysis/autonomous/tasks/{t1}", headers=member_hdr)
                assert get_after_narrow.status_code == 200, get_after_narrow.text
                narrow_dump = json.dumps(get_after_narrow.json(), ensure_ascii=False)
                assert "华南" not in narrow_dump
                assert "华北" not in narrow_dump
                assert get_after_narrow.json()["steps"][0]["nodes_executed"] is False

                # 下一步（Step 2）：上一步 ALL_ROWS 结果已失效，模型收到的 execution_evidence 必须为空
                r2 = client.post(f"/api/v1/tenant/analysis/autonomous/tasks/{t1}/step", headers=member_hdr, json={})
                assert r2.status_code == 200, r2.text
                assert seen_evidence_by_call[-1] == []
                s2 = r2.json()["steps"][1]
                assert s2["evidence_json"].get("invalidated_prior_evidence_steps") == [1]
                assert s2["nodes_executed"] is True
                s2_groups = s2["evidence_json"]["execution_summary"]["group_rows"]
                assert [g["keys"]["region"] for g in s2_groups] == ["华东"]

                # --- 场景 2：持久文件数据集追加新批次（数据版本变更） ---
                batch_cols = [
                    {"index": 1, "name": "region", "kind": "dimension"},
                    {"index": 2, "name": "period", "kind": "dimension"},
                    {"index": 3, "name": "store_id", "kind": "dimension"},
                    {"index": 4, "name": "price", "kind": "measure"},
                ]
                append_r = client.post(
                    f"/api/v1/tenant/analysis/datasets/{ds_id}/batches",
                    headers=admin_hdr,
                    json={
                        "expected_version": _current_ds_version(),
                        "original_filename": "batch2.csv",
                        "batch_label": "第二批价格修正",
                        "xlsx": base64.b64encode(_build_regional_price_csv(drop_region="华南").encode("utf-8")).decode(
                            "ascii"
                        ),
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": batch_cols,
                    },
                )
                assert append_r.status_code == 200, append_r.text

                # 下一步（Step 3）：因数据集版本与输入版本变更，Step 2 的旧版本结果必须失效
                r3 = client.post(f"/api/v1/tenant/analysis/autonomous/tasks/{t1}/step", headers=member_hdr, json={})
                assert r3.status_code == 200, r3.text
                assert seen_evidence_by_call[-1] == []
                assert 2 in (r3.json()["steps"][2]["evidence_json"].get("invalidated_prior_evidence_steps") or [])

                # 紧接着 Step 4（同一版本、同一授权、未过期）：仅 Step 3 的新版本结果有效进入 execution_evidence
                r4 = client.post(f"/api/v1/tenant/analysis/autonomous/tasks/{t1}/step", headers=member_hdr, json={})
                assert r4.status_code == 200, r4.text
                assert [ev["step_no"] for ev in seen_evidence_by_call[-1]] == [3]

                # --- 场景 3：超过 5 分钟 TTL 后旧中间结果自动失效 ---
                now_holder[0] = now_holder[0] + timedelta(minutes=6)
                r5 = client.post(f"/api/v1/tenant/analysis/autonomous/tasks/{t1}/step", headers=member_hdr, json={})
                assert r5.status_code == 200, r5.text
                assert seen_evidence_by_call[-1] == []
                assert 4 in (r5.json()["steps"][4]["evidence_json"].get("invalidated_prior_evidence_steps") or [])

                # --- 场景 4：Phase 2/2.5 并发期间数据集版本变更（TOCTOU）必须 409 拒绝落盘 ---
                def _mutate_dataset_in_flight() -> None:
                    resp = client.post(
                        f"/api/v1/tenant/analysis/datasets/{ds_id}/batches",
                        headers=admin_hdr,
                        json={
                            "expected_version": _current_ds_version(),
                            "original_filename": "batch3.csv",
                            "batch_label": "并发变更批",
                            "xlsx": base64.b64encode(
                                "region,period,store_id,price\n华东,2026-03,E1,11\n华东,2026-03,E2,13\n".encode()
                            ).decode("ascii"),
                            "sheet": "CSV",
                            "file_format": "csv",
                            "selected_columns": batch_cols,
                        },
                    )
                    assert resp.status_code == 200, resp.text

                in_flight_hook[0] = _mutate_dataset_in_flight
                r6 = client.post(f"/api/v1/tenant/analysis/autonomous/tasks/{t1}/step", headers=member_hdr, json={})
                assert r6.status_code == 409, r6.text
                assert r6.json()["detail"]["reason"] == "execution_context_stale"

                # --- 场景 5：项目成员降级为 viewer（撤销 run 权限） ---
                proj_get = client.get(f"/api/v1/tenant/analysis/projects/{project_id}", headers=admin_hdr)
                assert proj_get.status_code == 200, proj_get.text
                proj_upd = client.put(
                    f"/api/v1/tenant/analysis/projects/{project_id}/members",
                    headers=admin_hdr,
                    json={
                        "version": int(proj_get.json()["version"]),
                        "members": [
                            {"grantee_type": "employee", "grantee_id": member_emp_id, "role": "viewer"},
                        ],
                    },
                )
                assert proj_upd.status_code == 200, proj_upd.text

                t2 = str(
                    client.post(
                        "/api/v1/tenant/analysis/autonomous/tasks",
                        headers=member_hdr,
                        json={"canvas_id": cv_id, "goal": "按 region 分析 price 均价", "max_steps": 2},
                    ).json()["id"]
                )
                viewer_step = client.post(
                    f"/api/v1/tenant/analysis/autonomous/tasks/{t2}/step", headers=member_hdr, json={}
                )
                assert viewer_step.status_code == 200, viewer_step.text
                vs_body = viewer_step.json()
                assert vs_body["nodes_executed"] is False
                assert vs_body["steps"][0]["execution_status"] == "skipped_no_execute_permission"
                assert all(f["category"] != "statistical_finding" for f in vs_body["findings"])

                # 对历史任务 t1，降级 viewer 后回读也必须隐藏历史实测结果且不再复用
                get_t1_viewer = client.get(f"/api/v1/tenant/analysis/autonomous/tasks/{t1}", headers=member_hdr)
                assert get_t1_viewer.status_code == 200, get_t1_viewer.text
                assert get_t1_viewer.json()["nodes_executed"] is False
                assert all(f["category"] != "statistical_finding" for f in get_t1_viewer.json()["findings"])
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


async def _add_backup_model_to_ai_chat_route(p_url: str, *, primary_model_id: UUID) -> UUID:
    engine = create_platform_engine(p_url)
    factory = create_platform_session_factory(engine)
    try:
        async with factory() as s, s.begin():
            primary = await s.get(AiModel, primary_model_id)
            assert primary is not None
            backup = AiModel(
                id=uuid4(),
                provider_code=AiProviderCode.DEEPSEEK,
                model_name="deepseek-backup-chat",
                display_name="DeepSeek Backup",
                input_price_per_million=Decimal("2.0"),
                output_price_per_million=Decimal("8.0"),
                enabled=True,
                version=1,
                updated_by_account_id=primary.updated_by_account_id,
            )
            s.add(backup)
            await s.flush()
            route = await s.scalar(
                sa.select(AiPlatformSceneRoute).where(AiPlatformSceneRoute.scene == AiScene.ANALYSIS_CHAT)
            )
            assert route is not None
            route.backup_model_id = backup.id
            await s.flush()
            return backup.id
    finally:
        await engine.dispose()


def test_q2_03_blocker1_pre_send_recheck_blocks_retry_and_backup_on_stale_evidence(
    platform_admin_url: str,
) -> None:
    """阻塞 1 回归（先红后绿）：网关每次发送前（含无效输出重试与主备切换）必须实时重验中间证据新鲜度与 TTL，
    期间若策略收窄/降权/超 TTL，下一次请求必须在发送前即以 409 execution_context_stale 拦截，绝不再发往模型。
    """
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
            now_holder = [datetime.now(UTC)]
            app.dependency_overrides[get_clock] = lambda: lambda: now_holder[0]
            with TestClient(app, base_url="https://testserver") as client:
                admin_hdr = _headers(
                    _login_tenant(client, username=tenant_a.initial_admin_username, tenant_id=tenant_a.tenant_id)
                )
                admin_emp_id = str(
                    client.get("/api/v1/session/me", headers=admin_hdr).json()["employee"]["employee_id"]
                )
                member_hdr = _headers(_login_tenant(client, username=member.username, tenant_id=tenant_a.tenant_id))
                member_emp_id = str(member_emp_uuid)

                primary_id = asyncio.run(_seed_ai_chat_route(p_url, enc_key=enc_key))
                backup_id = asyncio.run(_add_backup_model_to_ai_chat_route(p_url, primary_model_id=primary_id))
                set_tenant_model_tier_grants(client, admin_hdr, {primary_id: "summary", backup_id: "summary"})

                proj_id = str(
                    client.post(
                        "/api/v1/tenant/analysis/projects",
                        headers=admin_hdr,
                        json={
                            "name": "阻塞1发送前重验项目",
                            "members": [{"grantee_type": "employee", "grantee_id": member_emp_id, "role": "analyst"}],
                        },
                    ).json()["id"]
                )
                ds_r = client.post(
                    "/api/v1/tenant/analysis/datasets/file",
                    headers=admin_hdr,
                    json={
                        "name": "阻塞1区域采价表",
                        "project_id": proj_id,
                        "original_filename": "b1.csv",
                        "batch_label": "首批",
                        "xlsx": base64.b64encode(_build_regional_price_csv(drop_region="华东").encode()).decode(
                            "ascii"
                        ),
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

                def _set_member_scope(mode: str, values: list[str] | None = None) -> None:
                    ds_items = client.get(
                        "/api/v1/tenant/analysis/datasets", headers=admin_hdr, params={"project_id": proj_id}
                    ).json()["items"]
                    cur_ver = next(int(x["version"]) for x in ds_items if str(x["id"]) == ds_id)
                    mem_pol: dict[str, Any] = {
                        "project_id": proj_id,
                        "grantee_type": "employee",
                        "grantee_id": member_emp_id,
                        "effect": "allow",
                        "row_scope_mode": mode,
                        "allowed_operations": ["read", "run"],
                        "model_access_level": "summary",
                    }
                    if values is not None:
                        mem_pol["row_scope_config"] = {"column": "region", "values": values}
                    resp = client.put(
                        f"/api/v1/tenant/analysis/datasets/{ds_id}/policies",
                        headers=admin_hdr,
                        json={
                            "version": cur_ver,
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
                                mem_pol,
                            ],
                        },
                    )
                    assert resp.status_code == 200, resp.text

                _set_member_scope("all_rows")
                cv_id = str(
                    client.post(
                        "/api/v1/tenant/analysis/canvases",
                        headers=admin_hdr,
                        json={
                            "name": "阻塞1画布",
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
                    ).json()["id"]
                )

                # Step 1：正常实测汇总（ALL_ROWS）
                def _step1_decide(messages: list[ModelMessage], info: AgentInfo) -> dict[str, Any]:
                    ctx_obj = _extract_autonomous_ctx_and_assert_clean_egress(messages, info)
                    src = ctx_obj["sources"][0]
                    dim = next(c for c, r in src["columns"].items() if r == "dimension")
                    meas = next(c for c, r in src["columns"].items() if r == "measure")
                    return {
                        "action_kind": "add_summary",
                        "source_node": src["root"],
                        "group_by": [dim],
                        "measure_columns": [meas],
                        "agg_op": "avg",
                        "rationale": f"按 {dim} 汇总 {meas}。",
                    }

                set_ai_override(
                    app, get_ai_inner_model_builder, lambda _t, _to: (_make_function_model(_step1_decide), None)
                )
                tid = str(
                    client.post(
                        "/api/v1/tenant/analysis/autonomous/tasks",
                        headers=member_hdr,
                        json={"canvas_id": cv_id, "goal": "按 region 分析 price 均价", "max_steps": 5},
                    ).json()["id"]
                )
                r1 = client.post(f"/api/v1/tenant/analysis/autonomous/tasks/{tid}/step", headers=member_hdr, json={})
                assert r1.status_code == 200, r1.text
                assert r1.json()["steps"][0]["nodes_executed"] is True

                # 1A：无效输出触发重试的窗口内收窄行级策略 -> 第 2 次重试发送前必须被拦，不得发出第 2 次请求
                retry_send_count = 0

                def _invalid_then_narrow(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
                    nonlocal retry_send_count
                    retry_send_count += 1
                    ctx_obj = _extract_autonomous_ctx_and_assert_clean_egress(messages, info)
                    assert ctx_obj.get("execution_evidence"), "第 1 次发送应携带前步实测证据"
                    _set_member_scope("business_key", ["华东"])
                    # 返回无工具调用文本，迫使 pydantic-ai 发起重试
                    return ModelResponse(
                        parts=[TextPart("invalid-unstructured-output")],
                        usage=RequestUsage(input_tokens=40, output_tokens=10),
                    )

                set_ai_override(
                    app, get_ai_inner_model_builder, lambda _t, _to: (FunctionModel(_invalid_then_narrow), None)
                )
                r_retry = client.post(
                    f"/api/v1/tenant/analysis/autonomous/tasks/{tid}/step", headers=member_hdr, json={}
                )
                assert r_retry.status_code == 409, r_retry.text
                assert r_retry.json()["detail"]["reason"] == "execution_context_stale"
                assert retry_send_count == 1, f"重试窗口策略收窄后严禁发出第 2 次请求，实际发出 {retry_send_count} 次"

                # 恢复 ALL_ROWS 并执行新一步，重新建立新鲜实测证据；再测主模型超时切备选窗口
                _set_member_scope("all_rows")
                set_ai_override(
                    app, get_ai_inner_model_builder, lambda _t, _to: (_make_function_model(_step1_decide), None)
                )
                r2 = client.post(f"/api/v1/tenant/analysis/autonomous/tasks/{tid}/step", headers=member_hdr, json={})
                assert r2.status_code == 200, r2.text

                # 1B：主模型超时切备选的窗口内收窄策略（以及超 TTL）-> 备选发送前必须被拦，备选调用数为 0
                primary_calls = 0
                backup_calls = 0

                def _failover_builder(target: ResolvedModelTarget, _timeout: float) -> tuple[FunctionModel, None]:
                    is_backup = str(target.model_name) == "deepseek-backup-chat"

                    def _fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
                        nonlocal primary_calls, backup_calls
                        if is_backup:
                            backup_calls += 1
                            raise AssertionError("策略收窄后严禁向备选模型发出过期中间证据")
                        primary_calls += 1
                        ctx_obj = _extract_autonomous_ctx_and_assert_clean_egress(messages, info)
                        assert ctx_obj.get("execution_evidence")
                        _set_member_scope("business_key", ["华东"])
                        raise TimeoutError("simulated primary timeout")

                    return FunctionModel(_fn), None

                set_ai_override(app, get_ai_inner_model_builder, _failover_builder)
                r_fb = client.post(f"/api/v1/tenant/analysis/autonomous/tasks/{tid}/step", headers=member_hdr, json={})
                assert r_fb.status_code == 409, r_fb.text
                assert r_fb.json()["detail"]["reason"] == "execution_context_stale"
                assert primary_calls == 1
                assert backup_calls == 0

                # 1C：无效输出重试窗口内超过 5 分钟 TTL -> 第 2 次重试发送前必须被拦
                _set_member_scope("all_rows")
                set_ai_override(
                    app, get_ai_inner_model_builder, lambda _t, _to: (_make_function_model(_step1_decide), None)
                )
                r3 = client.post(f"/api/v1/tenant/analysis/autonomous/tasks/{tid}/step", headers=member_hdr, json={})
                assert r3.status_code == 200, r3.text

                ttl_send_count = 0

                def _invalid_then_expire_ttl(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
                    nonlocal ttl_send_count
                    ttl_send_count += 1
                    _extract_autonomous_ctx_and_assert_clean_egress(messages, info)
                    now_holder[0] = now_holder[0] + timedelta(minutes=6)
                    return ModelResponse(
                        parts=[TextPart("invalid-ttl-retry")],
                        usage=RequestUsage(input_tokens=40, output_tokens=10),
                    )

                set_ai_override(
                    app, get_ai_inner_model_builder, lambda _t, _to: (FunctionModel(_invalid_then_expire_ttl), None)
                )
                r_ttl = client.post(f"/api/v1/tenant/analysis/autonomous/tasks/{tid}/step", headers=member_hdr, json={})
                assert r_ttl.status_code == 409, r_ttl.text
                assert r_ttl.json()["detail"]["reason"] == "execution_context_stale"
                assert ttl_send_count == 1
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_q2_03_blocker2_readback_redacts_consuming_steps_rationale_findings_and_row_counts(
    platform_admin_url: str,
) -> None:
    """阻塞 2 回归（先红后绿）：历史回读撤权时必须同时覆盖消费了前步结果的非执行/执行步骤、
    decision_rationale、模型生成发现、bound_filter 字面量、scope_summary 及含实测行数的局限发现。
    """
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

                proj_id = str(
                    client.post(
                        "/api/v1/tenant/analysis/projects",
                        headers=admin_hdr,
                        json={
                            "name": "阻塞2回读脱敏项目",
                            "members": [{"grantee_type": "employee", "grantee_id": member_emp_id, "role": "analyst"}],
                        },
                    ).json()["id"]
                )
                ds_r = client.post(
                    "/api/v1/tenant/analysis/datasets/file",
                    headers=admin_hdr,
                    json={
                        "name": "阻塞2采价表",
                        "project_id": proj_id,
                        "original_filename": "b2.csv",
                        "batch_label": "首批",
                        "xlsx": base64.b64encode(_build_regional_price_csv(drop_region="华南").encode()).decode(
                            "ascii"
                        ),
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

                def _set_scope(mode: str, values: list[str] | None = None) -> None:
                    ds_items = client.get(
                        "/api/v1/tenant/analysis/datasets", headers=admin_hdr, params={"project_id": proj_id}
                    ).json()["items"]
                    cur_ver = next(int(x["version"]) for x in ds_items if str(x["id"]) == ds_id)
                    mem_pol: dict[str, Any] = {
                        "project_id": proj_id,
                        "grantee_type": "employee",
                        "grantee_id": member_emp_id,
                        "effect": "allow",
                        "row_scope_mode": mode,
                        "allowed_operations": ["read", "run"],
                        "model_access_level": "summary",
                    }
                    if values is not None:
                        mem_pol["row_scope_config"] = {"column": "region", "values": values}
                    resp = client.put(
                        f"/api/v1/tenant/analysis/datasets/{ds_id}/policies",
                        headers=admin_hdr,
                        json={
                            "version": cur_ver,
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
                                mem_pol,
                            ],
                        },
                    )
                    assert resp.status_code == 200, resp.text

                _set_scope("all_rows")
                cv_id = str(
                    client.post(
                        "/api/v1/tenant/analysis/canvases",
                        headers=admin_hdr,
                        json={
                            "name": "阻塞2画布",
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
                    ).json()["id"]
                )

                def _rich_model_decide(messages: list[ModelMessage], info: AgentInfo) -> dict[str, Any]:
                    ctx_obj = _extract_autonomous_ctx_and_assert_clean_egress(messages, info)
                    src = ctx_obj["sources"][0]
                    dims = [c for c, r in src["columns"].items() if r == "dimension"]
                    meas = next(c for c, r in src["columns"].items() if r == "measure")
                    completed = ctx_obj.get("completed_steps") or []
                    if not completed:
                        return {
                            "action_kind": "add_summary",
                            "source_node": src["root"],
                            "group_by": [dims[0]],
                            "measure_columns": [meas],
                            "agg_op": "avg",
                            "rationale": f"按 {dims[0]} 计算 {meas} 均价。",
                        }
                    ev = ctx_obj["execution_evidence"][0]
                    lowest_group = min(ev["groups"], key=lambda g: next(iter(g["metrics"].values())))
                    low_v = lowest_group["key_values"][dims[0]]
                    low_m_code, low_m_val = next(iter(lowest_group["metrics"].items()))
                    if len(completed) == 1:
                        return {
                            "action_kind": "add_filter",
                            "source_node": src["root"],
                            "filter_column": dims[0],
                            "filter_op": "eq",
                            "filter_value_code": low_v,
                            "rationale": f"实测发现 {low_v} 的 {low_m_code} 均值 {low_m_val} 最低，建立筛选分支。",
                            "proposed_findings": [
                                {
                                    "category": "hypothesis",
                                    "title": f"{low_v} 价格异常下降假设",
                                    "detail": f"前步实测 {low_v} 的 {low_m_code} 为 {low_m_val}，需下钻排查。",
                                }
                            ],
                        }
                    if len(completed) == 2:
                        # Step 3：直接将前步实测均值写入数值筛选字面量（落入 FilterNode.config.value）
                        return {
                            "action_kind": "add_filter",
                            "source_node": src["root"],
                            "filter_column": meas,
                            "filter_op": "le",
                            "filter_number_value": float(low_m_val),
                            "rationale": f"按 {low_v} 实测均价 {low_m_val} 筛出低价记录。",
                        }
                    # Step 4：不新增节点的 complete 步骤，消费前步实测并在 rationale 与 proposed_findings 引用 V/M
                    return {
                        "action_kind": "complete",
                        "rationale": f"核查结论：{low_v} 的 {low_m_code} 实测均值 {low_m_val} 显著低于其他区域。",
                        "proposed_findings": [
                            {
                                "category": "hypothesis",
                                "title": f"{low_v} 下钻核查摘要",
                                "detail": f"综合实测，{low_v} 的 {low_m_code} 均值为 {low_m_val}。",
                            }
                        ],
                    }

                set_ai_override(
                    app, get_ai_inner_model_builder, lambda _t, _to: (_make_function_model(_rich_model_decide), None)
                )
                tid = str(
                    client.post(
                        "/api/v1/tenant/analysis/autonomous/tasks",
                        headers=member_hdr,
                        json={"canvas_id": cv_id, "goal": "按 region 分析 price 均价并定位下降区域", "max_steps": 4},
                    ).json()["id"]
                )
                for _ in range(4):
                    sr = client.post(
                        f"/api/v1/tenant/analysis/autonomous/tasks/{tid}/step", headers=member_hdr, json={}
                    )
                    assert sr.status_code == 200, sr.text

                # 同时在 ALL_ROWS 下生成一条主动洞察（含实测汇总发现），验证 GET proactive-insights 撤权脱敏
                pro_r = client.post(
                    f"/api/v1/tenant/analysis/canvases/{cv_id}/proactive-insights",
                    headers=member_hdr,
                    json={"goal": "按 region 分析 price 均价"},
                )
                assert pro_r.status_code == 200, pro_r.text
                pro_before_dump = json.dumps(
                    client.get(
                        f"/api/v1/tenant/analysis/canvases/{cv_id}/proactive-insights", headers=member_hdr
                    ).json(),
                    ensure_ascii=False,
                )
                assert "华南" in pro_before_dump
                assert "19.2" in pro_before_dump

                # 撤权前确认：Step 2/3/4 确实把 V 代号还原成了「华南」并将 19.2 均价写入 rationale/工作副本筛选字面量
                before_dump = json.dumps(
                    client.get(f"/api/v1/tenant/analysis/autonomous/tasks/{tid}", headers=member_hdr).json(),
                    ensure_ascii=False,
                )
                assert "华南" in before_dump
                assert "19.2" in before_dump

                # 管理员收窄 member 策略为仅限「华东」
                _set_scope("business_key", ["华东"])

                # 检查 GET 单任务与 GET 列表回读：已撤权区域名「华南」「华北」、均价 19.2（含 working_plan
                # 与 plan_after 数值筛选字面量）、实测行数与 scope_summary 必须全部清除
                for label, payload in [
                    (
                        "GET task",
                        client.get(f"/api/v1/tenant/analysis/autonomous/tasks/{tid}", headers=member_hdr).json(),
                    ),
                    (
                        "LIST tasks",
                        next(
                            item
                            for item in client.get(
                                "/api/v1/tenant/analysis/autonomous/tasks",
                                headers=member_hdr,
                                params={"canvas_id": cv_id},
                            ).json()["items"]
                            if str(item["id"]) == tid
                        ),
                    ),
                ]:
                    dumped = json.dumps(payload, ensure_ascii=False)
                    assert "华南" not in dumped, f"{label} 仍泄露已撤权区域「华南」"
                    assert "华北" not in dumped, f"{label} 仍泄露已撤权区域「华北」"
                    assert "19.2" not in dumped, f"{label} 仍泄露已撤权区域均价 19.2"
                    assert "输入 " not in dumped, f"{label} 仍泄露撤权前实测输入行数"
                    assert "输出 3 行" not in dumped, f"{label} 仍泄露撤权前实测输出行数"
                    assert payload["nodes_executed"] is False
                    for st in payload["steps"]:
                        assert st["decision_rationale"] is None, (
                            f"{label} step {st['step_no']} 未隐藏 decision_rationale"
                        )
                        assert st["execution_summary"] is None
                    for finding in payload["findings"]:
                        assert finding["category"] != "statistical_finding"
                        assert finding["scope_summary"] is None
                        assert finding["execution_verified"] is False

                # 检查 GET proactive-insights 历史回读：同样不得泄露已撤权区域名、均价、行数或 scope_summary
                pro_after = client.get(
                    f"/api/v1/tenant/analysis/canvases/{cv_id}/proactive-insights", headers=member_hdr
                )
                assert pro_after.status_code == 200, pro_after.text
                pro_after_body = pro_after.json()
                pro_after_dump = json.dumps(pro_after_body, ensure_ascii=False)
                assert "华南" not in pro_after_dump
                assert "华北" not in pro_after_dump
                assert "19.2" not in pro_after_dump
                assert "输入 " not in pro_after_dump
                assert "输出 3 行" not in pro_after_dump
                for finding in pro_after_body["findings"]:
                    assert finding["category"] != "statistical_finding"
                    assert finding["scope_summary"] is None
                    assert finding["execution_verified"] is False
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_q2_03_blocker3_canvas_version_upgrade_and_working_plan_source_binding(
    platform_admin_url: str,
) -> None:
    """阻塞 3 回归（先红后绿）：
    1. 画布从 v1（数据集 A）升级为 v2（数据集 B）后，旧任务调用 step / resume
       必须返回 409 autonomous_canvas_version_stale；
    2. 即使正式画布已切到 v2（数据集 B），对旧任务的 GET 回读与授权指纹仍绑定实际工作副本来源（数据集 A）：
       收窄数据集 A 行级策略后，旧任务历史实测结果必须立即脱敏，即使数据集 B 仍为 ALL_ROWS；
    3. 任务推进期间画布并发升版（Phase 1 -> Phase 3），Phase 3 必须以 409 autonomous_canvas_version_stale 拒绝落盘。
    """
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

                proj_id = str(
                    client.post(
                        "/api/v1/tenant/analysis/projects",
                        headers=admin_hdr,
                        json={
                            "name": "阻塞3画布版本绑定项目",
                            "members": [{"grantee_type": "employee", "grantee_id": member_emp_id, "role": "analyst"}],
                        },
                    ).json()["id"]
                )

                def _create_ds(name: str, drop_region: str) -> str:
                    r = client.post(
                        "/api/v1/tenant/analysis/datasets/file",
                        headers=admin_hdr,
                        json={
                            "name": name,
                            "project_id": proj_id,
                            "original_filename": f"{name}.csv",
                            "batch_label": "首批",
                            "xlsx": base64.b64encode(
                                _build_regional_price_csv(drop_region=drop_region).encode()
                            ).decode("ascii"),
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
                    assert r.status_code == 200, r.text
                    return str(r.json()["id"])

                ds_a_id = _create_ds("数据集A", "华东")
                ds_b_id = _create_ds("数据集B", "华南")

                def _set_ds_policy(
                    ds_id: str, mode: str, values: list[str] | None = None, tier: str = "summary"
                ) -> None:
                    ds_items = client.get(
                        "/api/v1/tenant/analysis/datasets", headers=admin_hdr, params={"project_id": proj_id}
                    ).json()["items"]
                    cur_ver = next(int(x["version"]) for x in ds_items if str(x["id"]) == ds_id)
                    mem_pol: dict[str, Any] = {
                        "project_id": proj_id,
                        "grantee_type": "employee",
                        "grantee_id": member_emp_id,
                        "effect": "allow",
                        "row_scope_mode": mode,
                        "allowed_operations": ["read", "run"],
                        "model_access_level": tier,
                    }
                    if values is not None:
                        mem_pol["row_scope_config"] = {"column": "region", "values": values}
                    resp = client.put(
                        f"/api/v1/tenant/analysis/datasets/{ds_id}/policies",
                        headers=admin_hdr,
                        json={
                            "version": cur_ver,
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
                                mem_pol,
                            ],
                        },
                    )
                    assert resp.status_code == 200, resp.text

                _set_ds_policy(ds_a_id, "all_rows", tier="summary")
                _set_ds_policy(ds_b_id, "all_rows", tier="summary")

                cv_r = client.post(
                    "/api/v1/tenant/analysis/canvases",
                    headers=admin_hdr,
                    json={
                        "name": "阻塞3画布",
                        "project_id": proj_id,
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "src",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": ds_a_id},
                                }
                            ],
                            "edges": [],
                        },
                    },
                )
                assert cv_r.status_code == 200, cv_r.text
                cv_id = str(cv_r.json()["id"])

                model_calls = 0
                midflight_upgrade: list[Callable[[], None] | None] = [None]

                def _decide(messages: list[ModelMessage], info: AgentInfo) -> dict[str, Any]:
                    nonlocal model_calls
                    model_calls += 1
                    ctx_obj = _extract_autonomous_ctx_and_assert_clean_egress(messages, info)
                    if midflight_upgrade[0] is not None:
                        fn = midflight_upgrade[0]
                        midflight_upgrade[0] = None
                        fn()
                    src = ctx_obj["sources"][0]
                    dim = next(c for c, r in src["columns"].items() if r == "dimension")
                    meas = next(c for c, r in src["columns"].items() if r == "measure")
                    return {
                        "action_kind": "add_summary",
                        "source_node": src["root"],
                        "group_by": [dim],
                        "measure_columns": [meas],
                        "agg_op": "avg",
                        "rationale": f"按 {dim} 汇总 {meas}。",
                    }

                set_ai_override(app, get_ai_inner_model_builder, lambda _t, _to: (_make_function_model(_decide), None))

                t_v1 = str(
                    client.post(
                        "/api/v1/tenant/analysis/autonomous/tasks",
                        headers=member_hdr,
                        json={"canvas_id": cv_id, "goal": "按 region 分析 price 均价", "max_steps": 4},
                    ).json()["id"]
                )
                s1 = client.post(f"/api/v1/tenant/analysis/autonomous/tasks/{t_v1}/step", headers=member_hdr, json={})
                assert s1.status_code == 200, s1.text
                assert s1.json()["steps"][0]["nodes_executed"] is True
                assert "华南" in json.dumps(s1.json(), ensure_ascii=False)

                # 管理员把正式画布从 v1（数据集 A）升级为 v2（数据集 B）
                upd_v2 = client.post(
                    "/api/v1/tenant/analysis/canvases",
                    headers=admin_hdr,
                    json={
                        "id": cv_id,
                        "version": 1,
                        "name": "阻塞3画布",
                        "project_id": proj_id,
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "src",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": ds_b_id},
                                }
                            ],
                            "edges": [],
                        },
                    },
                )
                assert upd_v2.status_code == 200, upd_v2.text
                assert int(upd_v2.json()["version"]) == 2

                # 3A：旧任务调用 step 必须被 409 autonomous_canvas_version_stale 拦截，且零模型调用
                calls_before = model_calls
                stale_step = client.post(
                    f"/api/v1/tenant/analysis/autonomous/tasks/{t_v1}/step", headers=member_hdr, json={}
                )
                assert stale_step.status_code == 409, stale_step.text
                assert stale_step.json()["detail"]["reason"] == "autonomous_canvas_version_stale"
                assert model_calls == calls_before

                # 暂停后尝试 resume 也必须返回 409 autonomous_canvas_version_stale
                pause_r = client.post(f"/api/v1/tenant/analysis/autonomous/tasks/{t_v1}/pause", headers=member_hdr)
                assert pause_r.status_code == 200, pause_r.text
                stale_resume = client.post(
                    f"/api/v1/tenant/analysis/autonomous/tasks/{t_v1}/resume", headers=member_hdr
                )
                assert stale_resume.status_code == 409, stale_resume.text
                assert stale_resume.json()["detail"]["reason"] == "autonomous_canvas_version_stale"

                # 3B：正式画布已是 v2（数据集 B 仍为 ALL_ROWS），此时收窄工作副本来源数据集 A 为仅限「华东」
                # -> 回读旧任务 t_v1 必须按数据集 A 脱敏，不得泄露「华南」「华北」
                _set_ds_policy(ds_a_id, "business_key", ["华东"], tier="summary")
                get_v1 = client.get(f"/api/v1/tenant/analysis/autonomous/tasks/{t_v1}", headers=member_hdr)
                assert get_v1.status_code == 200, get_v1.text
                v1_dump = json.dumps(get_v1.json(), ensure_ascii=False)
                assert "华南" not in v1_dump
                assert "华北" not in v1_dump
                assert get_v1.json()["steps"][0]["nodes_executed"] is False

                # 3C：在 v2 新任务推进期间并发将正式画布升为 v3 ->
                # Phase 3 必须以 409 autonomous_canvas_version_stale 拒绝落盘
                t_v2 = str(
                    client.post(
                        "/api/v1/tenant/analysis/autonomous/tasks",
                        headers=member_hdr,
                        json={"canvas_id": cv_id, "goal": "按 region 分析 price 均价", "max_steps": 3},
                    ).json()["id"]
                )

                def _upgrade_to_v3() -> None:
                    r_v3 = client.post(
                        "/api/v1/tenant/analysis/canvases",
                        headers=admin_hdr,
                        json={
                            "id": cv_id,
                            "version": 2,
                            "name": "阻塞3画布-v3",
                            "project_id": proj_id,
                            "definition": {
                                "schema_version": 2,
                                "nodes": [
                                    {
                                        "id": "src",
                                        "type": "dataset",
                                        "config_version": 1,
                                        "config": {"dataset_id": ds_b_id},
                                    }
                                ],
                                "edges": [],
                            },
                        },
                    )
                    assert r_v3.status_code == 200, r_v3.text

                midflight_upgrade[0] = _upgrade_to_v3
                s_mid = client.post(
                    f"/api/v1/tenant/analysis/autonomous/tasks/{t_v2}/step", headers=member_hdr, json={}
                )
                assert s_mid.status_code == 409, s_mid.text
                assert s_mid.json()["detail"]["reason"] == "autonomous_canvas_version_stale"
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))
