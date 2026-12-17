"""Q2-08 (#383) 端到端验收：结构/汇总/样本/明细四档按需授权实际调用与三类安全反例。

覆盖：
1. 分析对话四档按需自动选档（已授权内默认生效、无需弹窗、最小必要原则）：
   - 结构（schema）-> 汇总（summary）-> 抽样诊断（sample，最多 10 行）-> 明细分片核对（detail，最多 30 行）；
   - 捕获实际发往模型网关的报文，验证各档位载荷与 `scope_kind` / `sample_limitation`，以及 `ai_messages` 零业务行残留。
2. 自主探索四档按需实际调用 + 默认优先汇总 + 否定/收紧指令不升档 + 越档停档局限说明：
   - 常规步骤默认 `summary`（`sample_rows=()`），否定指令「不要查看明细，只看汇总」绝不升档；
   - 抽样诊断自动发脱敏 `sample_rows`（`effective_model_access_level="sample"`），明细分片核对自动发 `detail_slice`；
   - 数据库 `analysis_autonomous_steps.evidence_json` 零明文业务行（仅存 AAD 加密密文且 API 响应自动剥离）；
   - 策略收紧为 `summary` 后请求抽样诊断：诚实停留在 `summary`、零行数据外发并产出 `limitation` 说明。
3. 反例 1（越档外发、租户缺口子集、未授权模型默认 none）：
   - 策略仅 `summary` 时分析对话请求 `sample`/`detail` 立即 403 `model_access_denied`、零模型调用；
   - 租户仅开放 `schema,detail`（缺口关闭 `summary`/`sample`）时，请求 `summary` 与 `sample` 均 403 拦截绝不反推放行；
   - 未授权新模型默认 `none` 全部 403 拦截、零模型调用。
4. 反例 2（行级范围裁剪 + hide 剔除 + mask 强制重掩码防伪装原文 + 文本与 BIGINT 数值 PII 脱敏 + 策略变更旧凭据立废）：
   - 行策略仅允许华东区 -> 华南区行零外发；
   - `secret_cost=hide` 彻底剔除；`merchant_name=mask`（含伪装 `**机密商户A`）强掩码零原文；
   - 文本列与 BIGINT 数值列手机号 `13800138000`、邮箱、身份证全脱敏；列键仅含 `F1..Fn`；
   - 管理员将 `price` 设为 `hide` 后，旧短时 `evidence` 令牌立即 AAD 失效被拒。
5. 反例 3（涉人来源与临时本地 Excel 即使模型授予 detail 仍强制封顶）：
   - 涉人员工画布与临时本地 Excel 请求 `sample`/`detail` 均 403 拦截、零模型调用、零行数据外发。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import uuid4

from fastapi.testclient import TestClient
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from app.core.ai_deps import get_ai_inner_model_builder
from app.core.config_registry import ANALYSIS_MODEL_ACCESS_LEVELS_KEY
from app.db.tenant.ai import AiMessage
from app.db.tenant.analysis import AnalysisAutonomousStep
from app.db.tenant.employees import Employee
from app.main import create_app
from tests.ai_overrides import set_ai_override
from tests.api.test_ai_chat_confirmations_and_retention_api import (
    _auth,
    _build_settings,
    _login_tenant,
    _make_streaming_model,
    _parse_sse_events,
    _seed_ai_chat_route,
)
from tests.api.test_analysis_chat import ANALYSIS, CHAT, set_tenant_model_tier_grants
from tests.api.test_data_sources import _temporary_external_pg_db
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import GOLDEN_ACCOUNT_PASSWORD, build_golden_sample, cleanup_golden_sample


def _extract_wire_text(messages: list[ModelMessage]) -> list[str]:
    out: list[str] = []
    for msg in messages:
        out.extend(c for part in msg.parts if isinstance((c := getattr(part, "content", None)), str))
    return out


def _set_tenant_allowed_tiers(client: TestClient, admin_hdr: dict[str, str], tiers_csv: str) -> None:
    cur_resp = client.get("/api/v1/tenant/settings", headers=admin_hdr)
    assert cur_resp.status_code == 200, cur_resp.text
    ver = int(cur_resp.json()["config_version"])
    put = client.put(
        "/api/v1/tenant/settings",
        headers=admin_hdr,
        json={
            "expected_version": ver,
            "changes": [{"key": ANALYSIS_MODEL_ACCESS_LEVELS_KEY, "action": "set", "value": tiers_csv}],
        },
    )
    assert put.status_code == 200, put.text


def test_q2_08_four_tier_model_access_chat_autonomous_and_all_counterexamples(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    # 15 行华东区 + 5 行华南区，含 hide 列 secret_cost、伪装掩码 **机密商户A、文本与 BIGINT 手机号 PII
    insert_rows: list[str] = []
    for i in range(1, 16):
        merchant = "**机密商户A" if i == 1 else f"普通商户{i}"
        note = (
            "异常备注 13800138000 / leak@example.com / 110105199001011234"
            if i == 1
            else ("" if i == 2 else f"华东采价记录{i}")
        )
        phone_num = 13800138000 if i == 1 else (13912345678 if i == 2 else 10000 + i)
        insert_rows.append(
            f"('C{i:03d}', '华东区', '品牌甲', '{merchant}', '{note}', {phone_num}, {20 + i}, {9990 + i})"
        )
    insert_rows.extend(
        f"('S{j:03d}', '华南区', '品牌乙', '华南保密商户{j}', '华南备注{j}', 1370000000{j}, {80 + j}, {8880 + j})"
        for j in range(1, 6)
    )

    with (
        temporary_platform_database(platform_admin_url) as (_, url),
        _temporary_external_pg_db(
            platform_admin_url,
            db_name=f"ext_q208_{uuid4().hex[:8]}",
            init_sql=[
                (
                    "CREATE TABLE market_inspect ("
                    "collect_id TEXT, region TEXT, brand TEXT, merchant_name TEXT, note TEXT, "
                    "contact_num BIGINT, price NUMERIC, secret_cost NUMERIC)"
                ),
                "INSERT INTO market_inspect VALUES " + ", ".join(insert_rows),
            ],
        ) as (biz_host, biz_port, biz_db, biz_user, biz_pass),
    ):
        sample = asyncio.run(build_golden_sample(url))
        tenant = sample.tenants["A"]
        settings = _build_settings(url, tmp_path)
        model_id = asyncio.run(_seed_ai_chat_route(url, enc_key=settings.config_encryption_key.get_secret_value()))

        captured_wire: list[str] = []
        autonomous_wire_contexts: list[dict[str, Any]] = []
        force_chat_retry_once: list[Callable[[], None] | None] = [None]

        def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            wire_parts = _extract_wire_text(messages)
            captured_wire.extend(wire_parts)

            # 自主探索结构化决策（output_tools = final_result）
            if info.output_tools:
                ctx_obj: dict[str, Any] | None = None
                for chunk in wire_parts:
                    if '"autonomous_context"' in chunk:
                        parsed = json.loads(chunk)
                        if isinstance(parsed, list) and parsed and isinstance(parsed[0], dict):
                            ctx_obj = parsed[0]
                            autonomous_wire_contexts.append(ctx_obj)
                            break
                assert ctx_obj is not None
                completed = ctx_obj.get("completed_steps") or []
                req_action = ctx_obj.get("requested_action")
                if req_action == "add_summary":
                    src = ctx_obj["sources"][0]
                    dim_code = next(k for k, role in src["columns"].items() if role == "dimension")
                    price_code = next(k for k, role in src["columns"].items() if role == "measure")
                    return ModelResponse(
                        parts=[
                            ToolCallPart(
                                "final_result",
                                {
                                    "action_kind": "add_summary",
                                    "source_node": src["root"],
                                    "group_by": [dim_code],
                                    "measure_columns": [price_code],
                                    "agg_op": "avg",
                                    "rationale": "构造分组均价汇总分支。",
                                },
                            )
                        ]
                    )
                if not completed:
                    # 第 1 步新增行级筛选（price > 20）以产出加密脱敏行切片
                    src = ctx_obj["sources"][0]
                    price_code = next(k for k, role in src["columns"].items() if role == "measure")
                    return ModelResponse(
                        parts=[
                            ToolCallPart(
                                "final_result",
                                {
                                    "action_kind": "add_filter",
                                    "source_node": src["root"],
                                    "filter_column": price_code,
                                    "filter_op": "gt",
                                    "filter_number_value": 10,
                                    "rationale": "先筛选有效正价记录供后续汇总与按需诊断。",
                                },
                            )
                        ]
                    )
                return ModelResponse(
                    parts=[
                        ToolCallPart(
                            "final_result",
                            {
                                "action_kind": "synthesize_findings",
                                "rationale": "已核查当前已获准档位下的数据依据并整理结论。",
                                "proposed_findings": [
                                    {
                                        "category": "hypothesis",
                                        "title": "按获准档位完成阶段核查",
                                        "detail": "仅依据当前获准档位内的受控片段形成假设性观察。",
                                        "confidence": "medium",
                                    }
                                ],
                            },
                        )
                    ]
                )

            # 分析对话两步工具协议（首次调工具，第二次输出 intent）
            intent_val = "fields"
            for chunk in wire_parts:
                if '"source":"intent"' in chunk:
                    parsed = json.loads(chunk)
                    if isinstance(parsed, list) and parsed and isinstance(parsed[0], dict):
                        intent_val = str(parsed[0].get("intent") or "fields")
                        break
            if info.function_tools:
                tool_name = info.function_tools[0].name
                return ModelResponse(parts=[ToolCallPart(tool_name, {})])
            if force_chat_retry_once[0] is not None:
                hook = force_chat_retry_once[0]
                force_chat_retry_once[0] = None
                hook()
                # 返回非法回答触发协议重试（invalid_answer），验证重试路径仍严格执行缺口与实时重验
                return ModelResponse(parts=[TextPart("invalid-non-json-retry-trigger")])
            return ModelResponse(parts=[TextPart(json.dumps({"intent": intent_val}))])

        app = create_app(settings=settings)
        set_ai_override(
            app, get_ai_inner_model_builder, lambda _target, _timeout: (_make_streaming_model(respond), None)
        )
        t_engine = create_engine(make_url(url).set(database=tenant.database_name), poolclass=NullPool)
        try:
            with TestClient(app) as client:
                admin_hdr = _auth(
                    _login_tenant(
                        client,
                        username=tenant.initial_admin_username,
                        password=GOLDEN_ACCOUNT_PASSWORD,
                        tenant_id=tenant.tenant_id,
                    )
                )
                # 开放四档模型访问并授予主模型 detail 档
                _set_tenant_allowed_tiers(client, admin_hdr, "schema,summary,sample,detail")
                set_tenant_model_tier_grants(client, admin_hdr, {model_id: "detail"})

                ds_src = client.post(
                    "/api/v1/tenant/data-sources",
                    headers=admin_hdr,
                    json={
                        "code": "q208_market_ro",
                        "name": "Q208外部市场库",
                        "db_kind": "postgresql",
                        "host": biz_host,
                        "port": biz_port,
                        "database_name": biz_db,
                        "schema_name": "public",
                        "username": biz_user,
                        "password": biz_pass,
                        "ssl_mode": "disable",
                        "allowed_tables": ["market_inspect"],
                    },
                )
                assert ds_src.status_code == 201, ds_src.text
                ds_source_id = str(ds_src.json()["id"])

                ds_resp = client.post(
                    f"{ANALYSIS}/datasets",
                    headers=admin_hdr,
                    json={
                        "name": "Q208市场巡检表",
                        "definition": {
                            "kind": "external",
                            "external": {
                                "source_id": ds_source_id,
                                "table": "market_inspect",
                                "person_related": False,
                                "columns": {
                                    "collect_id": "dimension",
                                    "region": "dimension",
                                    "brand": "dimension",
                                    "merchant_name": "dimension",
                                    "note": "dimension",
                                    "contact_num": "measure",
                                    "price": "measure",
                                    "secret_cost": "measure",
                                },
                            },
                        },
                    },
                )
                assert ds_resp.status_code == 200, ds_resp.text
                ds_id = str(ds_resp.json()["id"])

                emp_ds = client.post(
                    f"{ANALYSIS}/datasets",
                    headers=admin_hdr,
                    json={"name": "Q208涉人员工表", "definition": {"kind": "employees"}},
                )
                assert emp_ds.status_code == 200, emp_ds.text
                emp_ds_id = str(emp_ds.json()["id"])

                # 授权王芳操作市场表（行范围仅限华东区；secret_cost=hide；merchant_name=mask）与涉人表
                with Session(t_engine) as db:
                    wf_emp_id = db.scalar(
                        select(Employee.id).where(Employee.account_id == sample.accounts["王芳"].account_id)
                    )
                    assert wf_emp_id is not None
                with t_engine.begin() as db:
                    for perm in (
                        "analysis:canvas:read",
                        "analysis:canvas:manage",
                        "analysis:canvas:execute",
                        "analysis:dataset:read",
                        "user:employee:read",
                        "org:department:read",
                        "ai:assistant:use",
                    ):
                        db.execute(
                            text(
                                "INSERT INTO role_permissions(role_id, permission_code) "
                                "VALUES (:role, :code) ON CONFLICT DO NOTHING"
                            ),
                            {"role": tenant.roles["dept_manager"], "code": perm},
                        )

                def _set_market_policy(
                    *,
                    model_level: str = "detail",
                    field_policies: dict[str, str] | None = None,
                ) -> None:
                    pv = client.get(f"{ANALYSIS}/datasets/{ds_id}/policies", headers=admin_hdr).json()["version"]
                    fp = field_policies or {
                        "collect_id": "plain",
                        "region": "plain",
                        "brand": "plain",
                        "merchant_name": "mask",
                        "note": "plain",
                        "contact_num": "plain",
                        "price": "plain",
                        "secret_cost": "hide",
                    }
                    pr = client.put(
                        f"{ANALYSIS}/datasets/{ds_id}/policies",
                        headers=admin_hdr,
                        json={
                            "version": pv,
                            "policies": [
                                {
                                    "project_id": None,
                                    "grantee_type": "employee",
                                    "grantee_id": str(wf_emp_id),
                                    "effect": "allow",
                                    "row_scope_mode": "business_key",
                                    "row_scope_config": {"filters": [{"column": "region", "values": ["华东区"]}]},
                                    "field_policies": fp,
                                    "allowed_operations": ["read", "run", "edit"],
                                    "model_access_level": model_level,
                                }
                            ],
                        },
                    )
                    assert pr.status_code == 200, pr.text

                _set_market_policy(model_level="detail")

                # 涉人表也尝试配置策略 detail，用于验证反例 3 仍被安全红线强制封顶
                pv_emp = client.get(f"{ANALYSIS}/datasets/{emp_ds_id}/policies", headers=admin_hdr).json()["version"]
                pr_emp = client.put(
                    f"{ANALYSIS}/datasets/{emp_ds_id}/policies",
                    headers=admin_hdr,
                    json={
                        "version": pv_emp,
                        "policies": [
                            {
                                "project_id": None,
                                "grantee_type": "employee",
                                "grantee_id": str(wf_emp_id),
                                "effect": "allow",
                                "row_scope_mode": "department_domain",
                                "row_scope_config": {},
                                "field_policies": {},
                                "allowed_operations": ["read", "run", "edit"],
                                "model_access_level": "detail",
                            }
                        ],
                    },
                )
                assert pr_emp.status_code == 200, pr_emp.text

                wf_hdr = _auth(
                    _login_tenant(
                        client,
                        username=sample.accounts["王芳"].username,
                        password=GOLDEN_ACCOUNT_PASSWORD,
                        tenant_id=tenant.tenant_id,
                    )
                )

                # 保存含明细节点（root）与汇总节点（agg）的非涉人市场画布
                market_def = {
                    "schema_version": 2,
                    "nodes": [
                        {"id": "root", "type": "dataset", "config_version": 1, "config": {"dataset_id": ds_id}},
                        {
                            "id": "agg",
                            "type": "aggregate",
                            "config_version": 1,
                            "config": {
                                "groups": ["brand"],
                                "measures": [{"op": "avg", "column": "price", "alias": "avg_price"}],
                            },
                        },
                    ],
                    "edges": [
                        {
                            "id": "e1",
                            "source": "root",
                            "source_port": "output",
                            "target": "agg",
                            "target_port": "main",
                            "ordinal": 0,
                        }
                    ],
                }
                canvas = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=wf_hdr,
                    json={"name": "Q208四档市场画布", "definition": market_def},
                ).json()
                canvas_id = str(canvas["id"])

                # 运行正式画布，同时获得 agg 的 summary 凭据和 root 的受控脱敏 row_slice 凭据
                run_resp = client.post(
                    f"{ANALYSIS}/canvases/{canvas_id}/execute",
                    headers=wf_hdr,
                    json={"run_id": str(uuid4()), "version": 1},
                )
                assert run_resp.status_code == 200, run_resp.text
                run_nodes = {n["node_id"]: n for n in run_resp.json()["nodes"]}
                agg_evidence = run_nodes["agg"]["evidence"]
                root_evidence = run_nodes["root"]["evidence"]
                assert agg_evidence is not None
                assert root_evidence is not None
                # 运行结果本身已经按华东区裁剪为 15 行且无 secret_cost
                assert len(run_nodes["root"]["rows"]) == 15
                assert "secret_cost" not in run_nodes["root"]["columns"]

                cid = client.post(CHAT, headers=wf_hdr, json={"canvas_id": canvas_id}).json()["conversation_id"]

                # === 1. 分析对话四档按需自动选档（无需弹窗）+ 反例 2 脱敏报文验证 ===
                # 1a. schema 档：结构问答
                captured_wire.clear()
                r_schema = client.post(
                    f"{CHAT}/{cid}/chat",
                    headers=wf_hdr,
                    json={"question": "有哪些可用字段", "evidence": root_evidence},
                )
                assert r_schema.status_code == 200, r_schema.text
                ans_schema = next(
                    e["data"] for e in _parse_sse_events(r_schema.text) if e.get("type") == "data-analysis-answer"
                )
                assert ans_schema["effective_model_access_level"] == "schema"
                assert ans_schema["data_scope_kind"] == "schema_only"
                assert "sample_records" not in "\n".join(captured_wire)
                assert "华东区" not in "\n".join(captured_wire)

                # 1b. summary 档：汇总解读
                captured_wire.clear()
                r_sum = client.post(
                    f"{CHAT}/{cid}/chat",
                    headers=wf_hdr,
                    json={"question": "解读本次汇总结果", "evidence": agg_evidence},
                )
                assert r_sum.status_code == 200, r_sum.text
                ans_sum = next(
                    e["data"] for e in _parse_sse_events(r_sum.text) if e.get("type") == "data-analysis-answer"
                )
                assert ans_sum["effective_model_access_level"] == "summary"
                assert ans_sum["data_scope_kind"] == "full"
                assert "protected_stats" in "\n".join(captured_wire)
                assert "sample_records" not in "\n".join(captured_wire)

                # 1c. sample 档：按需抽样诊断（最多 10 行 + 四重脱敏防线 + 行级裁剪）
                captured_wire.clear()
                r_sample = client.post(
                    f"{CHAT}/{cid}/chat",
                    headers=wf_hdr,
                    json={"question": "抽样检查异常记录和脏值", "evidence": root_evidence},
                )
                assert r_sample.status_code == 200, r_sample.text
                ans_sample = next(
                    e["data"] for e in _parse_sse_events(r_sample.text) if e.get("type") == "data-analysis-answer"
                )
                assert ans_sample["effective_model_access_level"] == "sample"
                assert ans_sample["data_scope_kind"] == "sample"
                assert ans_sample["sample_limitation"]
                assert "有界抽样" in ans_sample["sample_limitation"]
                wire_sample = "\n".join(captured_wire)
                assert '"source":"sample_records"' in wire_sample
                assert '"returned_rows":10' in wire_sample
                assert '"total_rows":15' in wire_sample
                # 反例 2 严密断言：行裁剪(零华南)、hide 列(零 secret_cost/9991)、mask 伪装原文(零机密商户A)、
                # 文本与 BIGINT 手机号/邮箱/身份证 PII 脱敏、零真实列名
                for forbidden in (
                    "华南区",
                    "华南保密商户",
                    "secret_cost",
                    "9991",
                    "机密商户A",
                    "13800138000",
                    "13912345678",
                    "leak@example.com",
                    "110105199001011234",
                    "merchant_name",
                    "contact_num",
                ):
                    assert forbidden not in wire_sample, f"sample 报文意外泄露：{forbidden}"
                assert "[手机号]" in wire_sample
                assert "[邮箱]" in wire_sample
                assert "[身份证号]" in wire_sample

                # 1d. detail 档：按需明细分片核对（15 行均在 30 行分片上限内，区别于 sample 10 行）
                captured_wire.clear()
                r_detail = client.post(
                    f"{CHAT}/{cid}/chat",
                    headers=wf_hdr,
                    json={"question": "核对明细分片记录", "evidence": root_evidence},
                )
                assert r_detail.status_code == 200, r_detail.text
                ans_detail = next(
                    e["data"] for e in _parse_sse_events(r_detail.text) if e.get("type") == "data-analysis-answer"
                )
                assert ans_detail["effective_model_access_level"] == "detail"
                assert ans_detail["data_scope_kind"] == "detail_slice"
                assert ans_detail["sample_limitation"]
                assert "有界明细分片" in ans_detail["sample_limitation"]
                wire_detail = "\n".join(captured_wire)
                assert '"source":"detail_records"' in wire_detail
                assert '"returned_rows":15' in wire_detail
                for forbidden in ("华南区", "secret_cost", "机密商户A", "13800138000", "leak@example.com"):
                    assert forbidden not in wire_detail

                # 数据库 ai_messages 零样本/明细行残留
                with Session(t_engine) as db:
                    msgs = db.scalars(select(AiMessage).where(AiMessage.conversation_id == cid)).all()
                    msg_dump = json.dumps(
                        [{"ui": m.ui_message, "model": m.model_messages} for m in msgs], ensure_ascii=False
                    )
                    for forbidden in ("华东采价记录", "机密商户A", "13800138000", "sample_records", "detail_records"):
                        assert forbidden not in msg_dump

                # === 2. 自主探索四档按需实际调用 + 否定/收紧优先 + 数据库零明文行 ===
                start_task = client.post(
                    f"{ANALYSIS}/autonomous/tasks",
                    headers=wf_hdr,
                    json={"canvas_id": canvas_id, "goal": "分析华东区市场价格并排查异常", "max_steps": 6},
                )
                assert start_task.status_code == 200, start_task.text
                task_id = str(start_task.json()["id"])

                # Step 1：首次执行筛选节点 -> 仅发 schema；执行后在库中仅加密存 sanitized_rows_ciphertext
                autonomous_wire_contexts.clear()
                st1 = client.post(f"{ANALYSIS}/autonomous/tasks/{task_id}/step", headers=wf_hdr, json={})
                assert st1.status_code == 200, st1.text
                step1 = st1.json()["steps"][-1]
                assert step1["effective_model_access_level"] == "schema"
                assert step1["data_scope_kind"] == "schema_only"
                assert step1["nodes_executed"] is True
                # 响应 JSON 中绝不暴露密文或明文行
                assert "sanitized_rows_ciphertext" not in json.dumps(step1, ensure_ascii=False)
                assert "华东采价记录1" not in json.dumps(step1, ensure_ascii=False)
                # 数据库中也绝无明文行残留
                with Session(t_engine) as db:
                    s1_row = db.scalar(
                        select(AnalysisAutonomousStep).where(
                            AnalysisAutonomousStep.task_id == task_id,
                            AnalysisAutonomousStep.step_no == 1,
                        )
                    )
                    assert s1_row is not None
                    s1_db_dump = json.dumps(s1_row.evidence_json, ensure_ascii=False)
                    assert "sanitized_rows_ciphertext" in s1_db_dump
                    for forbidden in ("华东采价记录1", "机密商户A", "13800138000", "华南区"):
                        assert forbidden not in s1_db_dump

                # Step 2：常规步骤默认优先 summary（零 sample_rows）
                autonomous_wire_contexts.clear()
                st2 = client.post(
                    f"{ANALYSIS}/autonomous/tasks/{task_id}/step",
                    headers=wf_hdr,
                    json={"instruction": "总结当前价格趋势"},
                )
                assert st2.status_code == 200, st2.text
                step2 = st2.json()["steps"][-1]
                assert step2["effective_model_access_level"] == "summary"
                assert step2["data_scope_kind"] == "full"
                assert autonomous_wire_contexts[-1]["effective_level"] == "summary"
                assert all(not ev["sample_rows"] for ev in autonomous_wire_contexts[-1]["execution_evidence"])

                # Step 3：否定与收紧指令「不要查看明细，只看汇总」绝不可误升档
                autonomous_wire_contexts.clear()
                st3 = client.post(
                    f"{ANALYSIS}/autonomous/tasks/{task_id}/step",
                    headers=wf_hdr,
                    json={"instruction": "不要查看明细，只看汇总"},
                )
                assert st3.status_code == 200, st3.text
                step3 = st3.json()["steps"][-1]
                assert step3["effective_model_access_level"] == "summary"
                assert autonomous_wire_contexts[-1]["effective_level"] == "summary"
                assert all(not ev["sample_rows"] for ev in autonomous_wire_contexts[-1]["execution_evidence"])

                # Step 4：按需抽样诊断 -> 自动启用 sample 档（最多 10 行、四重脱敏、零华南/隐藏列/伪装原文/数值 PII）
                autonomous_wire_contexts.clear()
                st4 = client.post(
                    f"{ANALYSIS}/autonomous/tasks/{task_id}/step",
                    headers=wf_hdr,
                    json={"instruction": "抽样诊断脏值和清洗规则异常记录"},
                )
                assert st4.status_code == 200, st4.text
                step4 = st4.json()["steps"][-1]
                assert step4["effective_model_access_level"] == "sample"
                assert step4["data_scope_kind"] == "sample"
                assert step4["sample_limitation"]
                assert "有界抽样" in step4["sample_limitation"]
                ctx4 = autonomous_wire_contexts[-1]
                assert ctx4["effective_level"] == "sample"
                sample_ev4 = next(ev for ev in ctx4["execution_evidence"] if ev["sample_rows"])
                assert sample_ev4["scope_kind"] == "sample"
                assert len(sample_ev4["sample_rows"]) == 10
                ctx4_dump = json.dumps(ctx4, ensure_ascii=False)
                for forbidden in (
                    "华南区",
                    "secret_cost",
                    "9991",
                    "机密商户A",
                    "13800138000",
                    "13912345678",
                    "leak@example.com",
                    "merchant_name",
                ):
                    assert forbidden not in ctx4_dump
                assert "[手机号]" in ctx4_dump

                # Step 5：按需明细分片核对 -> 自动启用 detail 档（15 行全量有界切片）
                autonomous_wire_contexts.clear()
                st5 = client.post(
                    f"{ANALYSIS}/autonomous/tasks/{task_id}/step",
                    headers=wf_hdr,
                    json={"instruction": "核对明细分片逐行差异记录"},
                )
                assert st5.status_code == 200, st5.text
                step5 = st5.json()["steps"][-1]
                assert step5["effective_model_access_level"] == "detail"
                assert step5["data_scope_kind"] == "detail_slice"
                assert step5["sample_limitation"]
                assert "有界明细分片" in step5["sample_limitation"]
                ctx5 = autonomous_wire_contexts[-1]
                assert ctx5["effective_level"] == "detail"
                detail_ev5 = next(ev for ev in ctx5["execution_evidence"] if ev["sample_rows"])
                assert detail_ev5["scope_kind"] == "detail_slice"
                assert len(detail_ev5["sample_rows"]) == 15

                # === 3. 反例 1：策略仅 summary 阻断越档 + 租户缺口子集阻断中间档 + 未授权模型默认 none ===
                # 3a. 策略收紧为 summary
                _set_market_policy(model_level="summary")
                # 策略变更令旧短时凭据立即失效，需先重跑获取新凭据再验证 403 越档拦截
                r_old_ev = client.post(
                    f"{CHAT}/{cid}/chat",
                    headers=wf_hdr,
                    json={"question": "抽样检查异常记录", "evidence": root_evidence},
                )
                assert r_old_ev.status_code == 422  # 旧凭据 AAD 策略签名立废

                run_sum_only = client.post(
                    f"{ANALYSIS}/canvases/{canvas_id}/execute",
                    headers=wf_hdr,
                    json={"run_id": str(uuid4()), "version": 1},
                )
                assert run_sum_only.status_code == 200
                sum_root_ev = {n["node_id"]: n for n in run_sum_only.json()["nodes"]}["root"]["evidence"]
                # 策略仅 summary 时，非汇总节点绝不签发任何包含行数据的加密凭据
                assert sum_root_ev is None

                captured_wire.clear()
                for over_q in ("抽样检查异常记录和脏值", "核对明细分片记录"):
                    r_over = client.post(
                        f"{CHAT}/{cid}/chat",
                        headers=wf_hdr,
                        json={"question": over_q},
                    )
                    assert r_over.status_code == 403, r_over.text
                    assert r_over.json()["detail"]["reason"] == "model_access_denied"
                assert captured_wire == []  # 零模型调用、零行数据外发

                # 自主探索在策略仅 summary 下请求抽样：绝不越档外发行，诚实停留 summary 并附局限说明
                autonomous_wire_contexts.clear()
                st6 = client.post(
                    f"{ANALYSIS}/autonomous/tasks/{task_id}/step",
                    headers=wf_hdr,
                    json={"instruction": "抽样诊断脏值和清洗规则"},
                )
                assert st6.status_code == 200, st6.text
                step6 = st6.json()["steps"][-1]
                assert step6["effective_model_access_level"] in ("schema", "summary")
                assert step6["sample_limitation"]
                assert "未外发任何行数据" in step6["sample_limitation"]
                assert all(not ev["sample_rows"] for ev in autonomous_wire_contexts[-1]["execution_evidence"])

                # 3b. 租户档位子集存在缺口（仅开放 schema,detail，刻意关闭 summary 和 sample）
                _set_market_policy(model_level="detail")
                _set_tenant_allowed_tiers(client, admin_hdr, "schema,detail")
                run_gap = client.post(
                    f"{ANALYSIS}/canvases/{canvas_id}/execute",
                    headers=wf_hdr,
                    json={"run_id": str(uuid4()), "version": 1},
                ).json()
                gap_nodes = {n["node_id"]: n for n in run_gap["nodes"]}

                captured_wire.clear()
                r_gap_sum = client.post(
                    f"{CHAT}/{cid}/chat",
                    headers=wf_hdr,
                    json={"question": "解读本次汇总结果", "evidence": gap_nodes["agg"]["evidence"]},
                )
                assert r_gap_sum.status_code == 403
                r_gap_sample = client.post(
                    f"{CHAT}/{cid}/chat",
                    headers=wf_hdr,
                    json={"question": "抽样检查异常记录", "evidence": gap_nodes["root"]["evidence"]},
                )
                assert r_gap_sample.status_code == 403
                assert r_gap_sample.json()["detail"]["denied_reason"] == "tenant_tier_not_allowed"
                assert captured_wire == []  # 缺口档位零模型调用，绝不以 detail 反推放行！

                # 但已开放的 detail 档仍可正常生效，且在未开 summary 时（含重试！）
                # 实发报文与 limitation 绝不含 total_rows 与「共 15 行」
                captured_wire.clear()
                force_chat_retry_once[0] = lambda: None
                r_gap_detail = client.post(
                    f"{CHAT}/{cid}/chat",
                    headers=wf_hdr,
                    json={"question": "核对明细分片记录", "evidence": gap_nodes["root"]["evidence"]},
                )
                assert r_gap_detail.status_code == 200, r_gap_detail.text
                wire_gap_detail = "\n".join(captured_wire)
                assert '"source":"detail_records"' in wire_gap_detail
                assert '"source":"issue_code","code":"invalid_answer"' in wire_gap_detail  # 证实经过了重试
                assert '"returned_rows":15' in wire_gap_detail
                assert '"total_rows"' not in wire_gap_detail
                assert "共 15 行" not in wire_gap_detail
                assert "未附带全量汇总统计" in wire_gap_detail
                ans_gap_detail = next(
                    e["data"] for e in _parse_sse_events(r_gap_detail.text) if e.get("type") == "data-analysis-answer"
                )
                assert ans_gap_detail["effective_model_access_level"] == "detail"
                assert ans_gap_detail["data_scope_kind"] == "detail_slice"
                assert ans_gap_detail["sample_limitation"]
                assert "共 15 行" not in ans_gap_detail["sample_limitation"]
                assert "未附带全量汇总统计" in ans_gap_detail["sample_limitation"]

                # 重试窗口内动态关闭 summary：原本携带 total_rows 的 detail 请求
                # 在重试外发前必须被实时拦截（零二次带总行数外发）
                _set_tenant_allowed_tiers(client, admin_hdr, "schema,summary,sample,detail")
                captured_wire.clear()
                force_chat_retry_once[0] = lambda: _set_tenant_allowed_tiers(client, admin_hdr, "schema,detail")
                r_retry_revoked = client.post(
                    f"{CHAT}/{cid}/chat",
                    headers=wf_hdr,
                    json={"question": "核对明细分片记录", "evidence": gap_nodes["root"]["evidence"]},
                )
                # 首次发送后重试触发前租户关闭 summary，gateway 在二次外发前实时拦截，
                # 流以明确错误终止且未发生二次含 total_rows 外发
                assert r_retry_revoked.status_code == 200
                retry_events = _parse_sse_events(r_retry_revoked.text)
                assert any(e.get("type") == "error" for e in retry_events)
                assert not any(e.get("type") == "data-analysis-answer" for e in retry_events)
                assert sum(1 for chunk in captured_wire if '"source":"detail_records"' in chunk) == 1
                assert '"code":"invalid_answer"' not in "\n".join(captured_wire)
                # 切回 schema,detail 继续验证自主探索缺口场景
                _set_tenant_allowed_tiers(client, admin_hdr, "schema,detail")

                # 3b-autonomous. 缺口子集 schema,detail 下自主探索含旧汇总步骤 + 切片步骤：
                # 实发网关载荷必须逐项剔除未经授权汇总（零 full、零 groups、零统计均值、零 row_count/row_delta）！
                gap_task_res = client.post(
                    f"{ANALYSIS}/autonomous/tasks",
                    headers=wf_hdr,
                    json={"canvas_id": canvas_id, "goal": "按 brand 分析 price 异常", "max_steps": 5},
                )
                assert gap_task_res.status_code == 200, gap_task_res.text
                gap_task_id = str(gap_task_res.json()["id"])
                # 步骤 1：执行筛选产生切片；步骤 2：显式执行 add_summary 产生旧汇总证据
                g_s1 = client.post(f"{ANALYSIS}/autonomous/tasks/{gap_task_id}/step", headers=wf_hdr, json={})
                assert g_s1.status_code == 200, g_s1.text
                g_s2 = client.post(
                    f"{ANALYSIS}/autonomous/tasks/{gap_task_id}/step",
                    headers=wf_hdr,
                    json={"action_kind": "add_summary", "instruction": "按 brand 求平均 price"},
                )
                assert g_s2.status_code == 200, g_s2.text
                # 步骤 3：请求 detail 核对 -> 允许发 detail_slice，但整包绝不得携带步骤 2 的 full 汇总/均值/行差
                autonomous_wire_contexts.clear()
                g_s3 = client.post(
                    f"{ANALYSIS}/autonomous/tasks/{gap_task_id}/step",
                    headers=wf_hdr,
                    json={"instruction": "核对明细分片逐行差异记录"},
                )
                assert g_s3.status_code == 200, g_s3.text
                gap_ctx3 = autonomous_wire_contexts[-1]
                assert gap_ctx3["effective_level"] == "detail"
                assert len(gap_ctx3["execution_evidence"]) == 1
                gap_ev = gap_ctx3["execution_evidence"][0]
                assert gap_ev["scope_kind"] == "detail_slice"
                assert gap_ev["groups"] == []
                assert gap_ev["row_count"] is None
                assert gap_ev["row_delta"] is None
                assert len(gap_ev["sample_rows"]) == 15
                assert '"full"' not in json.dumps(gap_ctx3, ensure_ascii=False)

                # 3b-sample-downgrade. 策略上限为 sample，自主探索请求 detail：
                # 实际降档发送 sample_rows，局限提示绝不得谎报「未外发任何行数据」
                _set_tenant_allowed_tiers(client, admin_hdr, "schema,summary,sample,detail")
                _set_market_policy(model_level="sample")
                down_task_res = client.post(
                    f"{ANALYSIS}/autonomous/tasks",
                    headers=wf_hdr,
                    json={"canvas_id": canvas_id, "goal": "分析华东区市场价格并排查异常", "max_steps": 4},
                )
                assert down_task_res.status_code == 200, down_task_res.text
                down_task_id = str(down_task_res.json()["id"])
                assert (
                    client.post(f"{ANALYSIS}/autonomous/tasks/{down_task_id}/step", headers=wf_hdr, json={}).status_code
                    == 200
                )
                autonomous_wire_contexts.clear()
                down_s2 = client.post(
                    f"{ANALYSIS}/autonomous/tasks/{down_task_id}/step",
                    headers=wf_hdr,
                    json={"instruction": "逐行核对明细分片记录"},
                )
                assert down_s2.status_code == 200, down_s2.text
                down_step2 = down_s2.json()["steps"][-1]
                assert down_step2["effective_model_access_level"] == "sample"
                assert down_step2["data_scope_kind"] == "sample"
                assert any(ev["sample_rows"] for ev in autonomous_wire_contexts[-1]["execution_evidence"])
                assert down_step2["sample_limitation"]
                assert "未外发任何行数据" not in down_step2["sample_limitation"]
                assert "降档至「样本」档仅发送有界脱敏样本切片" in down_step2["sample_limitation"]
                down_findings_text = json.dumps(down_s2.json()["findings"], ensure_ascii=False)
                assert "未外发任何行数据" not in down_findings_text

                # 3c. 未授权新模型默认 none：清零模型授权 -> 403 零模型调用
                _set_market_policy(model_level="detail")
                _set_tenant_allowed_tiers(client, admin_hdr, "schema,summary,sample,detail")
                set_tenant_model_tier_grants(client, admin_hdr, {})
                captured_wire.clear()
                r_unauth = client.post(
                    f"{CHAT}/{cid}/chat",
                    headers=wf_hdr,
                    json={"question": "有哪些可用字段"},
                )
                assert r_unauth.status_code == 403
                assert captured_wire == []

                # 恢复 detail 授权用于反例 3
                set_tenant_model_tier_grants(client, admin_hdr, {model_id: "detail"})

                # === 4. 反例 3：涉人来源与临时本地 Excel 即使模型授予 detail 仍强制封顶 ===
                # 4a. 涉人画布
                emp_canvas = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=wf_hdr,
                    json={
                        "name": "Q208涉人画布",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "emp",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": emp_ds_id},
                                }
                            ],
                            "edges": [],
                        },
                    },
                ).json()
                emp_cid = client.post(CHAT, headers=wf_hdr, json={"canvas_id": emp_canvas["id"]}).json()[
                    "conversation_id"
                ]
                emp_run = client.post(
                    f"{ANALYSIS}/canvases/{emp_canvas['id']}/execute",
                    headers=wf_hdr,
                    json={"run_id": str(uuid4()), "version": 1},
                )
                assert emp_run.status_code == 200
                # 涉人非汇总节点严禁签发任何 row_slice 凭据
                assert emp_run.json()["nodes"][0]["evidence"] is None

                captured_wire.clear()
                for q in ("抽样检查异常记录", "核对明细分片记录"):
                    r_emp_deny = client.post(f"{CHAT}/{emp_cid}/chat", headers=wf_hdr, json={"question": q})
                    assert r_emp_deny.status_code == 403, r_emp_deny.text
                    assert r_emp_deny.json()["detail"]["denied_reason"] == "source_purpose_cap_exceeded"
                assert captured_wire == []

                # 4b. 临时本地 Excel 画布
                excel_canvas = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=wf_hdr,
                    json={
                        "name": "Q208临时Excel画布",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "xl1",
                                    "type": "excel",
                                    "config_version": 1,
                                    "config": {"columns": {"brand": "dimension", "price": "measure"}},
                                }
                            ],
                            "edges": [],
                        },
                    },
                ).json()
                xl_cid = client.post(CHAT, headers=wf_hdr, json={"canvas_id": excel_canvas["id"]}).json()[
                    "conversation_id"
                ]
                captured_wire.clear()
                for q in ("抽样检查异常记录", "核对明细分片记录"):
                    r_xl_deny = client.post(f"{CHAT}/{xl_cid}/chat", headers=wf_hdr, json={"question": q})
                    assert r_xl_deny.status_code == 403, r_xl_deny.text
                    assert r_xl_deny.json()["detail"]["denied_reason"] == "source_purpose_cap_exceeded"
                assert captured_wire == []
        finally:
            t_engine.dispose()
            asyncio.run(cleanup_golden_sample(sample))
