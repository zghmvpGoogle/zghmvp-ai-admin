"""Q2-10（#385）端到端验收 2：计算证据全链路绑定、小样本抑制追溯、画布升级历史依据不可变与未执行反例 3。

严格使用真实 PG18 + FastAPI TestClient + `app.state.ai_inner_model_builder` 注入模拟模型，
全程零真实外发、零触碰业务库、零密钥泄露。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from uuid import uuid4

from fastapi.testclient import TestClient
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models import Model
from pydantic_ai.models.function import AgentInfo
from pydantic_ai.usage import RequestUsage

from app.ai.gateway import ResolvedModelTarget
from app.core.ai_deps import get_ai_inner_model_builder
from app.main import create_app
from tests.ai_overrides import set_ai_override
from tests.api.test_ai_chat_confirmations_and_retention_api import (
    _auth,
    _build_settings,
    _login_tenant,
    _make_streaming_model,
    _parse_sse_events,
)
from tests.api.test_analysis_chat import ANALYSIS, CHAT, set_tenant_model_tier_grants
from tests.api.test_data_sources import _temporary_external_pg_db
from tests.api.test_q2_09_fallback_recheck_and_revocation_api import _seed_primary_backup_v5_route
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import (
    GOLDEN_ACCOUNT_PASSWORD,
    build_golden_sample,
    cleanup_golden_sample,
)


def test_q2_10_analysis_chat_citations_rule_version_and_suppression_lineage(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """分析对话数值引用与小样本抑制全链路计算证据绑定：精确节点/端口/版本/锁定规则/口径且零外发血缘泄露。"""
    with (
        temporary_platform_database(platform_admin_url) as (_, url),
        _temporary_external_pg_db(
            platform_admin_url,
            db_name=f"ext_q210_lin_{uuid4().hex[:8]}",
            init_sql=[
                ("CREATE TABLE market_lin (collect_no TEXT, region TEXT, brand TEXT, price NUMERIC)"),
                (
                    "INSERT INTO market_lin VALUES "
                    "('C001', '华东区', 'A', 20), "
                    "('C001', '华东区', 'A', 99), "
                    "('C002', '华东区', 'B', 30), "
                    "('C003', '华南区', 'A', 40)"
                ),
                ("CREATE TABLE person_small_lin (employee_no TEXT, dept TEXT, score NUMERIC)"),
                ("INSERT INTO person_small_lin VALUES ('R1', '极小组', 80), ('R2', '极小组', 90)"),
            ],
        ) as (biz_host, biz_port, biz_db, biz_user, biz_pass),
    ):
        sample = asyncio.run(build_golden_sample(url))
        tenant = sample.tenants["A"]
        settings = _build_settings(url, tmp_path)
        primary_id, backup_id = asyncio.run(
            _seed_primary_backup_v5_route(url, enc_key=settings.config_encryption_key.get_secret_value())
        )
        captured_outbound: list[str] = []

        def _inner_builder(_target: ResolvedModelTarget, _timeout: float) -> tuple[Model, None]:
            def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
                captured_outbound.append(repr(messages))
                if info.function_tools:
                    return ModelResponse(
                        parts=[ToolCallPart(info.function_tools[0].name, {})],
                        usage=RequestUsage(input_tokens=160, output_tokens=30),
                    )
                return ModelResponse(
                    parts=[TextPart("facts")],
                    usage=RequestUsage(input_tokens=200, output_tokens=60),
                )

            return _make_streaming_model(respond), None

        app = create_app(settings=settings)
        set_ai_override(app, get_ai_inner_model_builder, _inner_builder)
        try:
            with TestClient(app, base_url="https://testserver") as client:
                admin_hdr = _auth(
                    _login_tenant(
                        client,
                        username=tenant.initial_admin_username,
                        password=GOLDEN_ACCOUNT_PASSWORD,
                        tenant_id=tenant.tenant_id,
                    )
                )
                admin_emp_id = client.get("/api/v1/session/me", headers=admin_hdr).json()["employee"]["employee_id"]
                set_tenant_model_tier_grants(client, admin_hdr, {primary_id: "summary", backup_id: "summary"})

                proj_id = client.post(
                    f"{ANALYSIS}/projects",
                    headers=admin_hdr,
                    json={"name": "计算证据验证项目", "description": "Q2-10 证据链路"},
                ).json()["id"]
                ds_src_id = client.post(
                    "/api/v1/tenant/data-sources",
                    headers=admin_hdr,
                    json={
                        "code": f"ds_lin_{uuid4().hex[:6]}",
                        "name": "采价证据源",
                        "db_kind": "postgresql",
                        "host": biz_host,
                        "port": biz_port,
                        "database_name": biz_db,
                        "schema_name": "public",
                        "username": biz_user,
                        "password": biz_pass,
                        "ssl_mode": "disable",
                        "allowed_tables": ["market_lin", "person_small_lin"],
                    },
                ).json()["id"]

                # 创建规则集 v1，随后升级到 v2；画布显式锁定 v1，验证证据忠实记录 v1（绝不误报 v2）
                rule_r = client.post(
                    f"{ANALYSIS}/rules",
                    headers=admin_hdr,
                    json={
                        "name": "品牌标准化规则",
                        "project_id": proj_id,
                        "rule_kind": "value_mapping",
                        "rules": [
                            {"rule_id": "r_a", "source": "A", "target": "甲品牌"},
                            {"rule_id": "r_b", "source": "B", "target": "乙品牌"},
                        ],
                    },
                )
                assert rule_r.status_code == 200, rule_r.text
                rule_set_id = rule_r.json()["id"]
                rule_v2 = client.post(
                    f"{ANALYSIS}/rules/{rule_set_id}/versions",
                    headers=admin_hdr,
                    json={
                        "expected_version": 1,
                        "change_note": "升级到 v2",
                        "rules": [
                            {"rule_id": "r_a", "source": "A", "target": "甲品牌新版"},
                            {"rule_id": "r_b", "source": "B", "target": "乙品牌"},
                        ],
                    },
                )
                assert rule_v2.status_code == 200, rule_v2.text
                assert rule_v2.json()["latest_version"] == 2

                ds_market_r = client.post(
                    f"{ANALYSIS}/datasets",
                    headers=admin_hdr,
                    json={
                        "name": "市场采价证据集",
                        "project_id": proj_id,
                        "definition": {
                            "kind": "external",
                            "external": {
                                "source_id": ds_src_id,
                                "table": "market_lin",
                                "person_related": False,
                                "columns": {
                                    "collect_no": "dimension",
                                    "region": "dimension",
                                    "brand": "dimension",
                                    "price": "measure",
                                },
                            },
                        },
                    },
                )
                assert ds_market_r.status_code == 200, ds_market_r.text
                ds_market_id = ds_market_r.json()["id"]
                pv_m = client.get(f"{ANALYSIS}/datasets/{ds_market_id}/policies", headers=admin_hdr).json()["version"]
                pol_m = client.put(
                    f"{ANALYSIS}/datasets/{ds_market_id}/policies",
                    headers=admin_hdr,
                    json={
                        "version": pv_m,
                        "policies": [
                            {
                                "grantee_type": "employee",
                                "grantee_id": admin_emp_id,
                                "project_id": proj_id,
                                "effect": "allow",
                                "row_scope_mode": "all_rows",
                                "allowed_operations": ["read", "run", "edit", "combine", "export"],
                                "model_access_level": "summary",
                                "field_policies": {},
                            }
                        ],
                    },
                )
                assert pol_m.status_code == 200, pol_m.text

                # 构图：dataset -> deduplicate -> filter -> standardize(locked v1) -> aggregate
                canvas_r = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=admin_hdr,
                    json={
                        "name": "采价全链路画布",
                        "project_id": proj_id,
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "src_m",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": ds_market_id},
                                },
                                {
                                    "id": "dedup_m",
                                    "type": "deduplicate",
                                    "config_version": 1,
                                    "config": {"keys": ["collect_no"], "order_by": "price", "descending": False},
                                },
                                {
                                    "id": "flt_m",
                                    "type": "filter",
                                    "config_version": 1,
                                    "config": {"column": "region", "op": "eq", "value": "华东区"},
                                },
                                {
                                    "id": "std_m",
                                    "type": "standardize",
                                    "config_version": 1,
                                    "config": {
                                        "column": "brand",
                                        "rule_set_id": rule_set_id,
                                        "rule_version": 1,
                                        "rules": [{"kind": "exact_map", "mapping": {"A": "甲品牌", "B": "乙品牌"}}],
                                    },
                                },
                                {
                                    "id": "agg_m",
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
                                    "source": "src_m",
                                    "source_port": "output",
                                    "target": "dedup_m",
                                    "target_port": "main",
                                    "ordinal": 0,
                                },
                                {
                                    "id": "e2",
                                    "source": "dedup_m",
                                    "source_port": "output",
                                    "target": "flt_m",
                                    "target_port": "main",
                                    "ordinal": 0,
                                },
                                {
                                    "id": "e3",
                                    "source": "flt_m",
                                    "source_port": "output",
                                    "target": "std_m",
                                    "target_port": "main",
                                    "ordinal": 0,
                                },
                                {
                                    "id": "e4",
                                    "source": "std_m",
                                    "source_port": "output",
                                    "target": "agg_m",
                                    "target_port": "main",
                                    "ordinal": 0,
                                },
                            ],
                        },
                    },
                )
                assert canvas_r.status_code == 200, canvas_r.text
                canvas_id = canvas_r.json()["id"]

                exec_r = client.post(f"{ANALYSIS}/canvases/{canvas_id}/execute", headers=admin_hdr, json={"version": 1})
                assert exec_r.status_code == 200, exec_r.text
                exec_body = exec_r.json()
                agg_node = next(n for n in exec_body["nodes"] if n["node_id"] == "agg_m")
                assert agg_node["evidence"] is not None
                node_ev = agg_node["node_evidence"]
                assert node_ev["plan_digest"]
                assert len(node_ev["plan_digest"]) == 64
                assert node_ev["canvas_version"] == 1
                assert node_ev["rule_versions"] == {rule_set_id: [1]}

                # 发起汇总问答，校验 AnalysisAnswer & AnalysisFactCitation 全链路计算证据
                conv_id = client.post(CHAT, headers=admin_hdr, json={"canvas_id": canvas_id}).json()["conversation_id"]
                captured_outbound.clear()
                chat_r = client.post(
                    f"{CHAT}/{conv_id}/chat",
                    headers=admin_hdr,
                    json={"question": "解读本次汇总结果", "evidence": agg_node["evidence"]},
                )
                assert chat_r.status_code == 200, chat_r.text
                ans_events = [e for e in _parse_sse_events(chat_r.text) if e.get("type") == "data-analysis-answer"]
                assert len(ans_events) == 1
                ans = ans_events[0]["data"]
                assert ans["node_id"] == "agg_m"
                assert ans["calculation_evidence"] is not None
                ev = ans["calculation_evidence"]
                assert ev["run_id"] == node_ev["run_id"]
                assert ev["node_id"] == "agg_m"
                assert ev["port"] == "output"
                assert ev["canvas_version"] == 1
                assert ev["plan_digest"] == node_ev["plan_digest"]
                assert ev["rule_versions"] == {rule_set_id: [1]}
                assert ev["scope_kind"] == "full"
                assert ev["suppressed"] is False
                assert any(src["source_id"] == f"dataset:{ds_market_id}" for src in ev["source_versions"])
                caliber_text = "\n".join(ev["caliber_summary"])
                assert "dedup_m" in caliber_text
                assert "去重主键：collect_no" in caliber_text
                assert "flt_m" in caliber_text
                assert "筛选条件：region = 华东区" in caliber_text
                assert "std_m" in caliber_text
                assert "业务标准化" in caliber_text
                assert "agg_m" in caliber_text
                assert "聚合口径：avg_price = avg(price)" in caliber_text

                assert len(ans["fact_citations"]) == 2
                for cit in ans["fact_citations"]:
                    assert cit["node_id"] == "agg_m"
                    assert cit["port"] == "output"
                    assert cit["calculation_evidence"]["run_id"] == node_ev["run_id"]
                    assert cit["calculation_evidence"]["plan_digest"] == node_ev["plan_digest"]
                    assert cit["calculation_evidence"]["rule_versions"] == {rule_set_id: [1]}

                # 零外发血缘明文泄露：模型请求体绝不含 plan_digest、真实列名、表名、过滤常量或规则名
                outbound_blob = "\n".join(captured_outbound)
                for secret_local in (
                    node_ev["plan_digest"],
                    "collect_no",
                    "华东区",
                    "市场采价证据集",
                    "品牌标准化规则",
                ):
                    assert secret_local not in outbound_blob, f"外发请求泄露本地血缘明文：{secret_local}"

                # --- 小样本抑制场景：涉人汇总被抑制时仍提供可追溯节点/运行/抑制说明且零被抑制数值 ---
                ds_person_r = client.post(
                    f"{ANALYSIS}/datasets",
                    headers=admin_hdr,
                    json={
                        "name": "涉人小样本表",
                        "project_id": proj_id,
                        "definition": {
                            "kind": "external",
                            "external": {
                                "source_id": ds_src_id,
                                "table": "person_small_lin",
                                "person_related": True,
                                "employee_no_column": "employee_no",
                                "columns": {
                                    "dept": "dimension",
                                    "score": "measure",
                                },
                            },
                        },
                    },
                )
                assert ds_person_r.status_code == 200, ds_person_r.text
                ds_person_id = ds_person_r.json()["id"]
                pv_p = client.get(f"{ANALYSIS}/datasets/{ds_person_id}/policies", headers=admin_hdr).json()["version"]
                pol_p = client.put(
                    f"{ANALYSIS}/datasets/{ds_person_id}/policies",
                    headers=admin_hdr,
                    json={
                        "version": pv_p,
                        "policies": [
                            {
                                "grantee_type": "employee",
                                "grantee_id": admin_emp_id,
                                "project_id": proj_id,
                                "effect": "allow",
                                "row_scope_mode": "department_domain",
                                "allowed_operations": ["read", "run", "edit", "combine", "export"],
                                "model_access_level": "summary",
                                "field_policies": {},
                            }
                        ],
                    },
                )
                assert pol_p.status_code == 200, pol_p.text
                c_person_r = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=admin_hdr,
                    json={
                        "name": "涉人小样本画布",
                        "project_id": proj_id,
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "src_p",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": ds_person_id},
                                },
                                {
                                    "id": "agg_p",
                                    "type": "aggregate",
                                    "config_version": 1,
                                    "config": {
                                        "groups": ["department_name"],
                                        "measures": [{"op": "distinct_person", "alias": "people_cnt"}],
                                    },
                                },
                            ],
                            "edges": [
                                {
                                    "id": "ep1",
                                    "source": "src_p",
                                    "source_port": "output",
                                    "target": "agg_p",
                                    "target_port": "main",
                                    "ordinal": 0,
                                }
                            ],
                        },
                    },
                )
                assert c_person_r.status_code == 200, c_person_r.text
                c_person_id = c_person_r.json()["id"]
                exec_p = client.post(
                    f"{ANALYSIS}/canvases/{c_person_id}/execute", headers=admin_hdr, json={"version": 1}
                )
                assert exec_p.status_code == 200, exec_p.text
                agg_p = next(n for n in exec_p.json()["nodes"] if n["node_id"] == "agg_p")
                assert agg_p["suppressed"] is True
                assert agg_p["evidence"] is not None

                conv_p = client.post(CHAT, headers=admin_hdr, json={"canvas_id": c_person_id}).json()["conversation_id"]
                chat_p = client.post(
                    f"{CHAT}/{conv_p}/chat",
                    headers=admin_hdr,
                    json={"question": "解读本次汇总结果", "evidence": agg_p["evidence"]},
                )
                assert chat_p.status_code == 200, chat_p.text
                ans_p = next(e for e in _parse_sse_events(chat_p.text) if e.get("type") == "data-analysis-answer")[
                    "data"
                ]
                assert ans_p["suppressed"] is True
                assert ans_p["fact_citations"] == []
                assert ans_p["node_id"] == "agg_p"
                p_ev = ans_p["calculation_evidence"]
                assert p_ev is not None
                assert p_ev["suppressed"] is True
                assert p_ev["small_groups"] >= 1
                assert p_ev["suppression_notice"]
                assert "小样本保护" in p_ev["suppression_notice"]
                assert "极小组" not in json.dumps(ans_p, ensure_ascii=False)
                assert "people_cnt" not in json.dumps(ans_p["fact_citations"], ensure_ascii=False)
        finally:
            asyncio.run(cleanup_golden_sample(sample))


def test_q2_10_autonomous_evidence_immutable_after_canvas_upgrade_and_unexecuted_guard(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """自主探索：已执行统计发现绑定当次执行证据且画布后续升级不重算；未执行假设零 run_id/证据；撤权后全部脱敏。"""
    with (
        temporary_platform_database(platform_admin_url) as (_, url),
        _temporary_external_pg_db(
            platform_admin_url,
            db_name=f"ext_q210_auto_{uuid4().hex[:8]}",
            init_sql=[
                "CREATE TABLE market_auto (region TEXT, brand TEXT, price NUMERIC)",
                "INSERT INTO market_auto VALUES ('华东区', '甲', 20), ('华东区', '乙', 30), ('华南区', '甲', 40)",
            ],
        ) as (biz_host, biz_port, biz_db, biz_user, biz_pass),
    ):
        sample = asyncio.run(build_golden_sample(url))
        tenant = sample.tenants["A"]
        settings = _build_settings(url, tmp_path)
        primary_id, backup_id = asyncio.run(
            _seed_primary_backup_v5_route(url, enc_key=settings.config_encryption_key.get_secret_value())
        )
        step_actions = ["add_summary", "synthesize_findings"]

        def _inner_builder(_target: ResolvedModelTarget, _timeout: float) -> tuple[Model, None]:
            def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
                assert info.output_tools
                wire = [c for m in messages for p in m.parts if isinstance((c := getattr(p, "content", None)), str)]
                ctx_obj: dict[str, Any] = {}
                for chunk in wire:
                    if '"autonomous_context"' in chunk:
                        parsed = json.loads(chunk)
                        if isinstance(parsed, list) and parsed and isinstance(parsed[0], dict):
                            ctx_obj = parsed[0]
                            break
                src = ctx_obj["sources"][0]
                dim_code = next(k for k, r in src["columns"].items() if r != "measure")
                meas_code = next(k for k, r in src["columns"].items() if r == "measure")
                action = step_actions.pop(0) if step_actions else "synthesize_findings"
                if action == "add_summary":
                    return ModelResponse(
                        parts=[
                            ToolCallPart(
                                "final_result",
                                {
                                    "action_kind": "add_summary",
                                    "source_node": src["root"],
                                    "group_by": [dim_code],
                                    "measure_columns": [meas_code],
                                    "agg_op": "avg",
                                    "rationale": "按区域统计平均价格以验证分布。",
                                },
                            )
                        ],
                        usage=RequestUsage(input_tokens=240, output_tokens=110),
                    )
                return ModelResponse(
                    parts=[
                        ToolCallPart(
                            "final_result",
                            {
                                "action_kind": "synthesize_findings",
                                "rationale": "整理假设与建议。",
                                "proposed_findings": [
                                    {
                                        "category": "hypothesis",
                                        "title": "区域价差可能受促销影响",
                                        "detail": "尚未获取促销台账，仅作为待验证假设。",
                                        "confidence": "low",
                                    },
                                    {
                                        "category": "recommendation",
                                        "title": "补充促销活动表复核",
                                        "detail": "建议后续关联渠道活动数据做交叉核对。",
                                        "confidence": "medium",
                                    },
                                ],
                            },
                        )
                    ],
                    usage=RequestUsage(input_tokens=220, output_tokens=100),
                )

            return _make_streaming_model(respond), None

        app = create_app(settings=settings)
        set_ai_override(app, get_ai_inner_model_builder, _inner_builder)
        try:
            with TestClient(app, base_url="https://testserver") as client:
                admin_hdr = _auth(
                    _login_tenant(
                        client,
                        username=tenant.initial_admin_username,
                        password=GOLDEN_ACCOUNT_PASSWORD,
                        tenant_id=tenant.tenant_id,
                    )
                )
                admin_emp_id = client.get("/api/v1/session/me", headers=admin_hdr).json()["employee"]["employee_id"]
                set_tenant_model_tier_grants(client, admin_hdr, {primary_id: "summary", backup_id: "summary"})

                proj_id = client.post(
                    f"{ANALYSIS}/projects",
                    headers=admin_hdr,
                    json={"name": "自主证据项目", "description": "Q2-10 自主探索证据"},
                ).json()["id"]
                ds_src_id = client.post(
                    "/api/v1/tenant/data-sources",
                    headers=admin_hdr,
                    json={
                        "code": f"ds_auto_{uuid4().hex[:6]}",
                        "name": "自主采价源",
                        "db_kind": "postgresql",
                        "host": biz_host,
                        "port": biz_port,
                        "database_name": biz_db,
                        "schema_name": "public",
                        "username": biz_user,
                        "password": biz_pass,
                        "ssl_mode": "disable",
                        "allowed_tables": ["market_auto"],
                    },
                ).json()["id"]
                ds_r = client.post(
                    f"{ANALYSIS}/datasets",
                    headers=admin_hdr,
                    json={
                        "name": "自主采价集",
                        "project_id": proj_id,
                        "definition": {
                            "kind": "external",
                            "external": {
                                "source_id": ds_src_id,
                                "table": "market_auto",
                                "person_related": False,
                                "columns": {
                                    "region": "dimension",
                                    "brand": "dimension",
                                    "price": "measure",
                                },
                            },
                        },
                    },
                )
                assert ds_r.status_code == 200, ds_r.text
                ds_id = ds_r.json()["id"]
                pv_a = client.get(f"{ANALYSIS}/datasets/{ds_id}/policies", headers=admin_hdr).json()["version"]
                pol_a = client.put(
                    f"{ANALYSIS}/datasets/{ds_id}/policies",
                    headers=admin_hdr,
                    json={
                        "version": pv_a,
                        "policies": [
                            {
                                "grantee_type": "employee",
                                "grantee_id": admin_emp_id,
                                "project_id": proj_id,
                                "effect": "allow",
                                "row_scope_mode": "all_rows",
                                "allowed_operations": ["read", "run", "edit", "combine", "export"],
                                "model_access_level": "summary",
                                "field_policies": {},
                            }
                        ],
                    },
                )
                assert pol_a.status_code == 200, pol_a.text
                c_r = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=admin_hdr,
                    json={
                        "name": "自主证据画布",
                        "project_id": proj_id,
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "src_a",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": ds_id},
                                }
                            ],
                            "edges": [],
                        },
                    },
                )
                assert c_r.status_code == 200, c_r.text
                canvas_id = c_r.json()["id"]

                task_id = client.post(
                    f"{ANALYSIS}/autonomous/tasks",
                    headers=admin_hdr,
                    json={"canvas_id": canvas_id, "goal": "按区域统计平均价格并归纳建议"},
                ).json()["id"]

                # Step 1：真实隔离执行 add_summary -> 产出带全链路计算证据的 statistical_finding
                s1 = client.post(f"{ANALYSIS}/autonomous/tasks/{task_id}/step", headers=admin_hdr, json={})
                assert s1.status_code == 200, s1.text
                # Step 2：整理假设与建议 -> 产出未执行 hypothesis/recommendation（零 evidence_run_id/证据）
                s2 = client.post(f"{ANALYSIS}/autonomous/tasks/{task_id}/step", headers=admin_hdr, json={})
                assert s2.status_code == 200, s2.text
                task_body = s2.json()

                stat_findings = [f for f in task_body["findings"] if f["category"] == "statistical_finding"]
                assert len(stat_findings) >= 1
                sf = next(f for f in stat_findings if f["evidence_node_id"] == "auto_agg_s1")
                assert sf["execution_verified"] is True
                assert sf["evidence_node_id"]
                assert sf["evidence_port"] == "output"
                assert sf["evidence_run_id"] is not None
                orig_ev = sf["calculation_evidence"]
                assert orig_ev is not None
                assert orig_ev["run_id"] == sf["evidence_run_id"]
                assert orig_ev["node_id"] == sf["evidence_node_id"]
                assert orig_ev["canvas_version"] == 1
                assert len(orig_ev["plan_digest"]) == 64
                assert any(src["source_id"] == f"dataset:{ds_id}" for src in orig_ev["source_versions"])
                assert any("聚合口径" in line for line in orig_ev["caliber_summary"])

                # 反例 3：未执行假设/建议必须严格零 run_id 与零 calculation_evidence
                unexecuted = [f for f in task_body["findings"] if f["category"] in ("hypothesis", "recommendation")]
                assert len(unexecuted) >= 2
                for uf in unexecuted:
                    assert uf["execution_verified"] is False
                    assert uf["evidence_run_id"] is None
                    assert uf["calculation_evidence"] is None

                # 预审回归：升级正式画布到 v2（同名新节点），回读历史任务时仍保留当次执行绑定（v1 + 原 plan_digest）
                upgrade_c = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=admin_hdr,
                    json={
                        "id": canvas_id,
                        "version": 1,
                        "name": "自主证据画布",
                        "project_id": proj_id,
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "src_a",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": ds_id},
                                },
                                {
                                    "id": sf["evidence_node_id"],
                                    "type": "aggregate",
                                    "config_version": 1,
                                    "config": {
                                        "groups": ["brand"],
                                        "measures": [{"op": "sum", "column": "price", "alias": "sum_price"}],
                                    },
                                },
                            ],
                            "edges": [
                                {
                                    "id": "eu1",
                                    "source": "src_a",
                                    "source_port": "output",
                                    "target": sf["evidence_node_id"],
                                    "target_port": "main",
                                    "ordinal": 0,
                                }
                            ],
                        },
                    },
                )
                assert upgrade_c.status_code == 200, upgrade_c.text
                assert upgrade_c.json()["version"] == 2

                reread = client.get(f"{ANALYSIS}/autonomous/tasks/{task_id}", headers=admin_hdr)
                assert reread.status_code == 200, reread.text
                reread_sf = next(f for f in reread.json()["findings"] if f["category"] == "statistical_finding")
                assert reread_sf["calculation_evidence"] == orig_ev
                assert reread_sf["calculation_evidence"]["canvas_version"] == 1
                assert reread_sf["calculation_evidence"]["plan_digest"] == orig_ev["plan_digest"]

                # 收紧字段策略（隐藏 price）-> 历史实测发现与 calculation_evidence 全部脱敏清空
                pv_hide = client.get(f"{ANALYSIS}/datasets/{ds_id}/policies", headers=admin_hdr).json()["version"]
                hide_r = client.put(
                    f"{ANALYSIS}/datasets/{ds_id}/policies",
                    headers=admin_hdr,
                    json={
                        "version": pv_hide,
                        "policies": [
                            {
                                "grantee_type": "employee",
                                "grantee_id": admin_emp_id,
                                "project_id": proj_id,
                                "effect": "allow",
                                "row_scope_mode": "all_rows",
                                "allowed_operations": ["read", "run", "edit", "combine", "export"],
                                "model_access_level": "summary",
                                "field_policies": {"price": "hide"},
                            }
                        ],
                    },
                )
                assert hide_r.status_code == 200, hide_r.text
                redacted = client.get(f"{ANALYSIS}/autonomous/tasks/{task_id}", headers=admin_hdr).json()
                assert all(
                    f["calculation_evidence"] is None and f["evidence_run_id"] is None for f in redacted["findings"]
                )
                assert all(s["execution_run_id"] is None for s in redacted["steps"])
        finally:
            asyncio.run(cleanup_golden_sample(sample))
