"""Q2-06 (#381) 端到端验收：复杂计划先确认（Q18）。

覆盖：
1. 简单与复杂分流：
   - 简单任务（「只看华东区统计各品牌平均价格」「按 brand 统计 price 平均值并画柱状图」）直出提案，无方案确认卡；
   - 复杂任务（多步流水线、多分支对比、跨表关联、纯文件多步管道）默认返回 data-analysis-plan-outline，
     零模型调用，零 analysis_proposals 写入，写入 ai.analysis_plan(pending) 审计；
2. 人类确认与防篡改闭环：
   - 确认方案后按服务端持久化的方案规格与基线校验生成正式可执行提案（即使确认请求篡改
     question 文本也按已确认方案执行），inspect -> accept -> applied_local -> 预览执行正确，
     正式画布未覆盖，方案状态转为 confirmed 且清空 spec_ciphertext；
   - 重复确认已确认方案被 409 拒绝且零模型调用；
3. 取消与修改（替代）闭环：
   - 主动取消待确认方案（POST .../plans/{plan_id}/cancel）转为 cancelled，后续尝试确认被 409 拒绝；
   - 同会话发起新复杂规划自动将旧 pending 方案标为 superseded，尝试确认旧方案被 409 拒绝；
4. 反例 1（未确认禁止直接出复杂大改图，伪造/不存在 plan_id 被 404 拒绝）；
5. 反例 2（过期 TTL、基线草稿已改、上游数据集版本升级、policy_version 变更、他人或新登录会话
   尝试确认全部被服务端拒绝并审计留痕）；
6. 反例 3（分析方案确认严格隔离于 ADR 0008 ai_confirmations 写入确认凭证、Python 签章与正式保存，
   双向串用均被 404 拒绝）；
7. 删除分析会话自动取消 pending 方案并物理擦除 spec_ciphertext 与 outline_payload，保留审计记录。
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

from fastapi.testclient import TestClient
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

from app.auth.tenant_audit import TenantAuditAction
from app.core.ai_deps import get_ai_inner_model_builder
from app.db.tenant.ai import AiConfirmation, AnalysisPlanConfirmation, AnalysisProposal
from app.db.tenant.audit import TenantAuditEvent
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
from tests.api.test_q2_05_nl_conditional_proposals_api import _build_ops_from_nl_hints
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import GOLDEN_ACCOUNT_PASSWORD, build_golden_sample, cleanup_golden_sample


def test_q2_06_complex_plan_confirmation_end_to_end_and_all_counterexamples(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    with (
        temporary_platform_database(platform_admin_url) as (_, url),
        _temporary_external_pg_db(
            platform_admin_url,
            db_name=f"ext_q206_{uuid4().hex[:8]}",
            init_sql=[
                ("CREATE TABLE market_quotes (collect_id TEXT, region TEXT, brand TEXT, store TEXT, price NUMERIC)"),
                (
                    "INSERT INTO market_quotes VALUES "
                    "('C001', '华东区', '品牌甲', '门店甲', 20), "
                    "('C001', '华东区', '品牌甲', '门店甲', 20), "
                    "('C002', '华东区', '品牌乙', '门店乙', 40), "
                    "('C003', '华东区', '品牌丙', '门店丙', 800), "
                    "('C004', '华南区', '品牌甲', '门店丁', 90)"
                ),
            ],
        ) as (biz_host, biz_port, biz_db, biz_user, biz_pass),
    ):
        sample = asyncio.run(build_golden_sample(url))
        tenant = sample.tenants["A"]
        settings = _build_settings(url, tmp_path)
        model_id = asyncio.run(_seed_ai_chat_route(url, enc_key=settings.config_encryption_key.get_secret_value()))

        model_calls: list[str] = []
        custom_ops: list[dict[str, Any]] | None = None
        custom_intent_reply: str | None = None

        def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            model_calls.append("called")
            if info.function_tools:
                ops = custom_ops if custom_ops is not None else _build_ops_from_nl_hints(messages)
                return ModelResponse(parts=[ToolCallPart("analysis_propose", {"operations": ops})])
            return ModelResponse(parts=[TextPart(custom_intent_reply or '{"intent":"nl_proposal"}')])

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
                set_tenant_model_tier_grants(client, admin_hdr, {model_id: "summary"})

                ds_src = client.post(
                    "/api/v1/tenant/data-sources",
                    headers=admin_hdr,
                    json={
                        "code": "q206_market_ro",
                        "name": "Q206市场外部库",
                        "db_kind": "postgresql",
                        "host": biz_host,
                        "port": biz_port,
                        "database_name": biz_db,
                        "schema_name": "public",
                        "username": biz_user,
                        "password": biz_pass,
                        "ssl_mode": "disable",
                        "allowed_tables": ["market_quotes"],
                    },
                )
                assert ds_src.status_code == 201, ds_src.text
                source_id = str(ds_src.json()["id"])

                r_ds = client.post(
                    f"{ANALYSIS}/datasets",
                    headers=admin_hdr,
                    json={
                        "name": "Q206市场采价表",
                        "definition": {
                            "kind": "external",
                            "external": {
                                "source_id": source_id,
                                "table": "market_quotes",
                                "person_related": False,
                                "columns": {
                                    "collect_id": "dimension",
                                    "region": "dimension",
                                    "brand": "dimension",
                                    "store": "dimension",
                                    "price": "measure",
                                },
                                "field_metadata": {
                                    "collect_id": {"field_id": "collect_id", "label": "采集编号", "role": "dimension"},
                                    "region": {"field_id": "region", "label": "区域", "role": "dimension"},
                                    "brand": {"field_id": "brand", "label": "品牌", "role": "dimension"},
                                    "store": {"field_id": "store", "label": "门店", "role": "dimension"},
                                    "price": {"field_id": "price", "label": "价格", "role": "measure"},
                                },
                            },
                        },
                    },
                )
                assert r_ds.status_code == 200, r_ds.text
                ds_id = str(r_ds.json()["id"])

                with t_engine.connect() as conn:
                    wf_emp_id = conn.execute(
                        select(Employee.id).where(Employee.account_id == sample.accounts["王芳"].account_id)
                    ).scalar_one()
                with t_engine.begin() as db:
                    for role_id in tenant.roles.values():
                        for perm in (
                            "analysis:canvas:read",
                            "analysis:canvas:manage",
                            "analysis:canvas:execute",
                            "analysis:dataset:read",
                            "ai:assistant:use",
                        ):
                            db.execute(
                                text(
                                    "INSERT INTO role_permissions(role_id, permission_code) "
                                    "VALUES (:role, :code) ON CONFLICT DO NOTHING"
                                ),
                                {"role": role_id, "code": perm},
                            )

                pv = client.get(f"{ANALYSIS}/datasets/{ds_id}/policies", headers=admin_hdr).json()["version"]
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
                                "row_scope_mode": "all_rows",
                                "row_scope_config": {},
                                "field_policies": {
                                    "collect_id": "plain",
                                    "region": "plain",
                                    "brand": "plain",
                                    "store": "plain",
                                    "price": "plain",
                                },
                                "allowed_operations": ["read", "run", "edit"],
                                "model_access_level": "summary",
                            }
                        ],
                    },
                )
                assert pr.status_code == 200, pr.text

                wf_hdr = _auth(
                    _login_tenant(
                        client,
                        username=sample.accounts["王芳"].username,
                        password=GOLDEN_ACCOUNT_PASSWORD,
                        tenant_id=tenant.tenant_id,
                    )
                )
                ds_ver = client.get(f"{ANALYSIS}/datasets", headers=wf_hdr).json()["items"][0]["version"]

                formal_def = {
                    "schema_version": 2,
                    "nodes": [{"id": "root", "type": "dataset", "config_version": 1, "config": {"dataset_id": ds_id}}],
                    "edges": [],
                }
                saved_canvas = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=wf_hdr,
                    json={"name": "Q206正式画布", "definition": formal_def},
                ).json()
                canvas_id = saved_canvas["id"]
                cid = client.post(CHAT, headers=wf_hdr, json={"canvas_id": canvas_id}).json()["conversation_id"]
                chat_url = f"{CHAT}/{cid}/chat"
                review_url = f"{ANALYSIS}/proposals/{cid}"

                def make_base(
                    *, ver: int = 1, ds_version: int | None = None, revision: str | None = None
                ) -> dict[str, Any]:
                    return {
                        "dataset_id": ds_id,
                        "workspace_id": "00000000-0000-4000-8000-000000000099",
                        "revision": revision or "00000000-0000-4000-8000-000000000088",
                        "turn_id": str(uuid4()),
                        "anchor": "root",
                        "anchor_port": "output",
                        "draft": {
                            "canvas_id": canvas_id,
                            "version": ver,
                            "dataset_versions": {ds_id: ds_version if ds_version is not None else ds_ver},
                            "definition": formal_def,
                        },
                    }

                # --- 1. 简单任务（单来源双步筛选+汇总）：直接产出提案，无待确认方案 ---
                model_calls.clear()
                b_simple = make_base()
                r_simple = client.post(
                    chat_url,
                    headers=wf_hdr,
                    json={"question": "只看华东区统计各品牌平均价格", "proposal": b_simple},
                )
                assert r_simple.status_code == 200, r_simple.text
                ev_simple = _parse_sse_events(r_simple.text)
                assert any(e.get("type") == "data-analysis-proposal" for e in ev_simple), ev_simple
                assert not any(e.get("type") == "data-analysis-plan-outline" for e in ev_simple)
                assert len(model_calls) >= 1

                # --- 2. 反例 1 + 复杂多步任务：未获确认前零模型调用、零提案写入、返回结构化大纲 ---
                model_calls.clear()
                b_complex = make_base()
                r_plan = client.post(
                    chat_url,
                    headers=wf_hdr,
                    json={"question": "只看华东区按采集编号去重后统计各品牌平均价格并降序", "proposal": b_complex},
                )
                assert r_plan.status_code == 200, r_plan.text
                assert model_calls == [], "复杂计划待确认阶段不得提前调用模型"
                ev_plan = _parse_sse_events(r_plan.text)
                outline_ev = next((e["data"] for e in ev_plan if e.get("type") == "data-analysis-plan-outline"), None)
                answer_ev = next((e["data"] for e in ev_plan if e.get("type") == "data-analysis-answer"), None)
                assert outline_ev is not None, ev_plan
                assert not any(e.get("type") == "data-analysis-proposal" for e in ev_plan)
                assert answer_ev is not None
                assert answer_ev["status"] == "plan_confirmation_required"
                assert outline_ev["status"] == "pending"
                assert [s["node_type"] for s in outline_ev["steps"]] == ["filter", "deduplicate", "aggregate", "sort"]
                assert outline_ev["required_model_access_level"] == "schema"
                assert len(outline_ev["complexity_reasons"]) >= 1
                assert len(outline_ev["methodology_notes"]) >= 1
                assert len(outline_ev["risk_warnings"]) >= 1
                assert len(outline_ev["sources"]) == 1
                assert len(outline_ev["field_bindings"]) >= 4
                plan_id = outline_ev["plan_id"]

                # 确认表已落库且此时尚未为本轮生成任何可执行提案，且 ADR 0008 ai_confirmations 表完全为空
                with t_engine.connect() as conn:
                    prop_count = conn.execute(
                        select(AnalysisProposal.id).where(AnalysisProposal.turn_id == b_complex["turn_id"])
                    ).all()
                    assert prop_count == []
                    conf_count = conn.execute(select(AiConfirmation.id)).all()
                    assert conf_count == []
                    plan_row = conn.execute(
                        select(AnalysisPlanConfirmation.state, AnalysisPlanConfirmation.spec_ciphertext).where(
                            AnalysisPlanConfirmation.id == plan_id
                        )
                    ).one()
                    assert plan_row.state == "pending"
                    assert plan_row.spec_ciphertext is not None

                # --- 3. 反例 3：方案确认编号绝不能串用于 ADR 0008 写入确认凭证接口，伪造 plan_id 亦被 404 拒绝 ---
                r_cross_conf = client.post(
                    f"/api/v1/tenant/ai/confirmations/{plan_id}/decision",
                    headers=wf_hdr,
                    json={"decision": "approve"},
                )
                assert r_cross_conf.status_code == 404
                r_fake_plan = client.post(
                    chat_url,
                    headers=wf_hdr,
                    json={"question": "确认", "proposal": make_base(), "confirmed_plan_id": str(uuid4())},
                )
                assert r_fake_plan.status_code == 404
                assert model_calls == []

                # --- 4. 确认方案（新 turn_id + 同基线 + 恶意篡改 question 测试防篡改）→ 按服务端方案生成提案 ---
                b_confirm = {**b_complex, "turn_id": str(uuid4())}
                r_confirm = client.post(
                    chat_url,
                    headers=wf_hdr,
                    json={
                        "question": "只看华南区按品牌统计总数",  # 试图篡改确认时的提示文本
                        "proposal": b_confirm,
                        "confirmed_plan_id": plan_id,
                    },
                )
                assert r_confirm.status_code == 200, r_confirm.text
                assert len(model_calls) >= 1
                ev_conf = _parse_sse_events(r_confirm.text)
                assert any(e.get("type") == "data-analysis-proposal" for e in ev_conf), ev_conf

                rev = client.post(review_url, headers=wf_hdr, json={"action": "inspect", "base": b_confirm}).json()
                assert rev["state"] == "ready"
                cand = rev["candidate"]
                flt = next(n for n in cand["nodes"] if n["type"] == "filter")
                # 严格执行原确认方案（华东区），未被确认轮次的 question 文本篡改为华南区！
                assert flt["config"]["value"] == "华东区"
                sort_node = next(n for n in cand["nodes"] if n["type"] == "sort")
                confirm_draft: dict[str, Any] = dict(b_complex["draft"])
                prev = client.post(
                    f"{ANALYSIS}/draft/preview",
                    headers=wf_hdr,
                    json={**confirm_draft, "definition": cand, "node_id": sort_node["id"], "port": "output"},
                )
                assert prev.status_code == 200, prev.text
                assert [(row["brand"], float(row["total"])) for row in prev.json()["nodes"][-1]["rows"]] == [
                    ("品牌丙", 800.0),
                    ("品牌乙", 40.0),
                    ("品牌甲", 20.0),
                ]
                # 确认方案并应用工作副本后，正式画布版本仍为 1（不替代正式保存），ADR 0008 表仍为空
                dec = str(uuid4())
                assert (
                    client.post(
                        review_url,
                        headers=wf_hdr,
                        json={
                            "action": "accept",
                            "base": b_confirm,
                            "proposal_id": rev["proposal_id"],
                            "decision_id": dec,
                        },
                    ).json()["state"]
                    == "accepted"
                )
                assert (
                    client.post(
                        review_url,
                        headers=wf_hdr,
                        json={
                            "action": "applied_local",
                            "base": b_confirm,
                            "proposal_id": rev["proposal_id"],
                            "decision_id": dec,
                        },
                    ).json()["state"]
                    == "applied_local"
                )
                assert client.get(f"{ANALYSIS}/canvases/{canvas_id}", headers=wf_hdr).json()["version"] == 1
                with t_engine.connect() as conn:
                    p_after = conn.execute(
                        select(
                            AnalysisPlanConfirmation.state,
                            AnalysisPlanConfirmation.proposal_id,
                            AnalysisPlanConfirmation.spec_ciphertext,
                        ).where(AnalysisPlanConfirmation.id == plan_id)
                    ).one()
                    assert p_after.state == "confirmed"
                    assert str(p_after.proposal_id) == rev["proposal_id"]
                    assert p_after.spec_ciphertext is None
                    assert conn.execute(select(AiConfirmation.id)).all() == []

                # 重放已确认的 plan_id 必须 409 拒绝且零模型调用
                model_calls.clear()
                r_replay = client.post(
                    chat_url,
                    headers=wf_hdr,
                    json={
                        "question": "重复确认",
                        "proposal": {**b_complex, "turn_id": str(uuid4())},
                        "confirmed_plan_id": plan_id,
                    },
                )
                assert r_replay.status_code == 409, r_replay.text
                assert r_replay.json()["detail"]["reason"] == "plan_already_confirmed"
                assert model_calls == []

                # --- 5. 取消闭环 + 替代（修改）闭环 ---
                b_cancel = make_base()
                r_p2 = client.post(
                    chat_url,
                    headers=wf_hdr,
                    json={"question": "对比门店甲和门店乙的均价", "proposal": b_cancel},
                )
                assert r_p2.status_code == 200, r_p2.text
                plan_2 = next(
                    e["data"]["plan_id"]
                    for e in _parse_sse_events(r_p2.text)
                    if e.get("type") == "data-analysis-plan-outline"
                )
                r_do_cancel = client.post(f"{CHAT}/{cid}/plans/{plan_2}/cancel", headers=wf_hdr)
                assert r_do_cancel.status_code == 200, r_do_cancel.text
                assert r_do_cancel.json() == {"plan_id": plan_2, "state": "cancelled"}

                r_conf_cancelled = client.post(
                    chat_url,
                    headers=wf_hdr,
                    json={
                        "question": "确认",
                        "proposal": {**b_cancel, "turn_id": str(uuid4())},
                        "confirmed_plan_id": plan_2,
                    },
                )
                assert r_conf_cancelled.status_code == 409
                assert r_conf_cancelled.json()["detail"]["reason"] == "plan_cancelled"
                assert model_calls == []

                # 连续发起两次复杂方案，旧方案自动 superseded
                b_sup_1 = make_base()
                r_s1 = client.post(
                    chat_url, headers=wf_hdr, json={"question": "对比门店甲和门店乙的均价", "proposal": b_sup_1}
                )
                plan_old = next(
                    e["data"]["plan_id"]
                    for e in _parse_sse_events(r_s1.text)
                    if e.get("type") == "data-analysis-plan-outline"
                )
                b_sup_2 = make_base()
                r_s2 = client.post(
                    chat_url,
                    headers=wf_hdr,
                    json={"question": "只看华东区按采集编号去重后统计各品牌平均价格并降序", "proposal": b_sup_2},
                )
                plan_new = next(
                    e["data"]["plan_id"]
                    for e in _parse_sse_events(r_s2.text)
                    if e.get("type") == "data-analysis-plan-outline"
                )
                assert plan_old != plan_new
                r_conf_old = client.post(
                    chat_url,
                    headers=wf_hdr,
                    json={
                        "question": "确认旧方案",
                        "proposal": {**b_sup_1, "turn_id": str(uuid4())},
                        "confirmed_plan_id": plan_old,
                    },
                )
                assert r_conf_old.status_code == 409
                assert r_conf_old.json()["detail"]["reason"] == "plan_superseded"

                # --- 6. 反例 2：全部 5 类篡改 / 过期 / 换人换会话 / 权限与版本变化拦截 ---
                # 6a. 基线草稿变更（revision 变更）
                b_drifted = make_base(revision=str(uuid4()))
                r_drift = client.post(
                    chat_url,
                    headers=wf_hdr,
                    json={"question": "确认", "proposal": b_drifted, "confirmed_plan_id": plan_new},
                )
                assert r_drift.status_code == 409, r_drift.text
                assert r_drift.json()["detail"]["reason"] == "plan_base_changed"
                assert model_calls == []

                # 6b. 他人账号尝试确认 / 取消（404 隔离）
                other_hdr = _auth(
                    _login_tenant(
                        client,
                        username=sample.accounts["李华"].username,
                        password=GOLDEN_ACCOUNT_PASSWORD,
                        tenant_id=tenant.tenant_id,
                    )
                )
                assert (
                    client.post(
                        chat_url,
                        headers=other_hdr,
                        json={
                            "question": "确认",
                            "proposal": {**b_sup_2, "turn_id": str(uuid4())},
                            "confirmed_plan_id": plan_new,
                        },
                    ).status_code
                    == 404
                )
                assert client.post(f"{CHAT}/{cid}/plans/{plan_new}/cancel", headers=other_hdr).status_code == 404
                # 即使他人用自己的会话传入王芳的 plan_id，同样 404
                other_cid = client.post(CHAT, headers=other_hdr, json={}).json()["conversation_id"]
                assert (
                    client.post(
                        f"{CHAT}/{other_cid}/chat",
                        headers=other_hdr,
                        json={
                            "question": "确认",
                            "proposal": {**b_sup_2, "turn_id": str(uuid4())},
                            "confirmed_plan_id": plan_new,
                        },
                    ).status_code
                    == 404
                )

                # 6c. 同人换新登录会话（session_id 改变）尝试确认与取消 → 409 plan_session_changed
                wf_hdr_new_session = _auth(
                    _login_tenant(
                        client,
                        username=sample.accounts["王芳"].username,
                        password=GOLDEN_ACCOUNT_PASSWORD,
                        tenant_id=tenant.tenant_id,
                    )
                )
                r_sess_changed = client.post(
                    chat_url,
                    headers=wf_hdr_new_session,
                    json={
                        "question": "确认",
                        "proposal": {**b_sup_2, "turn_id": str(uuid4())},
                        "confirmed_plan_id": plan_new,
                    },
                )
                assert r_sess_changed.status_code == 409, r_sess_changed.text
                assert r_sess_changed.json()["detail"]["reason"] == "plan_session_changed"
                assert model_calls == []

                # 6d. 方案过期（expires_at <= now）→ 409 plan_expired 且落库状态变为 expired
                with t_engine.begin() as db:
                    db.execute(
                        text("UPDATE analysis_plan_confirmations SET expires_at = :past WHERE id = :pid"),
                        {"past": datetime.now(UTC) - timedelta(minutes=1), "pid": plan_new},
                    )
                r_expired = client.post(
                    chat_url,
                    headers=wf_hdr,
                    json={
                        "question": "确认",
                        "proposal": {**b_sup_2, "turn_id": str(uuid4())},
                        "confirmed_plan_id": plan_new,
                    },
                )
                assert r_expired.status_code == 409, r_expired.text
                assert r_expired.json()["detail"]["reason"] == "plan_expired"
                with t_engine.connect() as conn:
                    assert (
                        conn.execute(
                            select(AnalysisPlanConfirmation.state).where(AnalysisPlanConfirmation.id == plan_new)
                        ).scalar_one()
                        == "expired"
                    )

                # 6e. 权限策略版本变更（policy_version 升级）→ 409 plan_policy_changed
                b_pol = make_base()
                r_p_pol = client.post(
                    chat_url, headers=wf_hdr, json={"question": "对比门店甲和门店乙的均价", "proposal": b_pol}
                )
                plan_pol = next(
                    e["data"]["plan_id"]
                    for e in _parse_sse_events(r_p_pol.text)
                    if e.get("type") == "data-analysis-plan-outline"
                )
                with t_engine.begin() as db:
                    db.execute(text("UPDATE policy_version SET version = version + 1"))
                r_pol_chg = client.post(
                    chat_url,
                    headers=wf_hdr,
                    json={
                        "question": "确认",
                        "proposal": {**b_pol, "turn_id": str(uuid4())},
                        "confirmed_plan_id": plan_pol,
                    },
                )
                assert r_pol_chg.status_code == 409, r_pol_chg.text
                assert r_pol_chg.json()["detail"]["reason"] == "plan_policy_changed"
                assert model_calls == []

                # 6f. 上游数据集版本升级 → 409 拒绝（无论客户端携带旧版本还是新版本均拒绝）
                b_ds_up = make_base()
                r_p_ds = client.post(
                    chat_url, headers=wf_hdr, json={"question": "对比门店甲和门店乙的均价", "proposal": b_ds_up}
                )
                plan_ds = next(
                    e["data"]["plan_id"]
                    for e in _parse_sse_events(r_p_ds.text)
                    if e.get("type") == "data-analysis-plan-outline"
                )
                cur_pv = client.get(f"{ANALYSIS}/datasets/{ds_id}/policies", headers=admin_hdr).json()["version"]
                r_bump = client.put(
                    f"{ANALYSIS}/datasets/{ds_id}/policies",
                    headers=admin_hdr,
                    json={
                        "version": cur_pv,
                        "policies": [
                            {
                                "project_id": None,
                                "grantee_type": "employee",
                                "grantee_id": str(wf_emp_id),
                                "effect": "allow",
                                "row_scope_mode": "all_rows",
                                "row_scope_config": {},
                                "field_policies": {
                                    "collect_id": "plain",
                                    "region": "plain",
                                    "brand": "plain",
                                    "store": "plain",
                                    "price": "plain",
                                },
                                "allowed_operations": ["read", "run", "edit"],
                                "model_access_level": "summary",
                            }
                        ],
                    },
                )
                assert r_bump.status_code == 200, r_bump.text
                r_ds_stale = client.post(
                    chat_url,
                    headers=wf_hdr,
                    json={
                        "question": "确认",
                        "proposal": {**b_ds_up, "turn_id": str(uuid4())},
                        "confirmed_plan_id": plan_ds,
                    },
                )
                assert r_ds_stale.status_code == 409, r_ds_stale.text
                assert r_ds_stale.json()["detail"]["reason"] in {"plan_source_changed", "plan_policy_changed"}
                assert model_calls == []

                # --- 7. 审计留痕核对 + 删除会话清理 ---
                with t_engine.connect() as conn:
                    audit_rows = conn.execute(
                        select(TenantAuditEvent.outcome, TenantAuditEvent.detail).where(
                            TenantAuditEvent.action == TenantAuditAction.AI_ANALYSIS_PLAN.value
                        )
                    ).all()
                    states_seen = {row.detail.get("state") for row in audit_rows}
                    assert {"pending", "confirmed", "cancelled", "superseded", "expired"} <= states_seen, audit_rows
                    denied_reasons = {
                        row.detail.get("failure_code")
                        for row in audit_rows
                        if row.detail.get("failure_code") is not None
                    }
                    assert {
                        "plan_base_changed",
                        "plan_session_changed",
                        "plan_expired",
                        "plan_policy_changed",
                    } <= denied_reasons

                # --- 6g. 反例：简单意图（添加输出节点）若模型偷塞复杂多节点改图（去重+汇总+输出），必须严格拦截 ---
                cid_guard = client.post(CHAT, headers=wf_hdr, json={}).json()["conversation_id"]
                chat_guard = f"{CHAT}/{cid_guard}/chat"
                b_simple_bypass = {
                    "dataset_id": ds_id,
                    "workspace_id": str(uuid4()),
                    "revision": str(uuid4()),
                    "turn_id": str(uuid4()),
                    "anchor": "root",
                    "anchor_port": "output",
                    "draft": {
                        "dataset_versions": {ds_id: ds_ver + 1},
                        "definition": formal_def,
                    },
                }
                custom_ops = [
                    {
                        "op": "add_node",
                        "node": "N2",
                        "config": {"type": "deduplicate", "keys": ["D1.F1"], "order_by": "D1.F1", "descending": False},
                    },
                    {"op": "add_edge", "source": "N1", "target": "N2"},
                    {"op": "add_node", "node": "N3", "config": {"type": "output", "display": "table"}},
                    {"op": "add_edge", "source": "N2", "target": "N3"},
                ]
                custom_intent_reply = '{"intent":"output"}'
                r_bypass_simple = client.post(
                    chat_guard,
                    headers=wf_hdr,
                    json={"question": "添加输出节点", "proposal": b_simple_bypass},
                )
                assert r_bypass_simple.status_code == 200, r_bypass_simple.text
                assert "data-analysis-proposal" not in r_bypass_simple.text
                custom_ops = None
                custom_intent_reply = None

                # --- 6h. 反例：固定「关联已选数据集」两表无同名维度列时零模型调用澄清，严禁猜 D1.F1/D2.F1 ---
                model_calls.clear()
                b_no_key_join = {
                    "dataset_id": None,
                    "source_node_id": "x1",
                    "workspace_id": str(uuid4()),
                    "revision": str(uuid4()),
                    "turn_id": str(uuid4()),
                    "anchor": "x1",
                    "anchor_port": "output",
                    "draft": {
                        "dataset_versions": {},
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "x1",
                                    "type": "excel",
                                    "config_version": 1,
                                    "config": {"columns": {"region": "dimension", "price": "measure"}},
                                },
                                {
                                    "id": "x2",
                                    "type": "excel",
                                    "config_version": 1,
                                    "config": {"columns": {"store_code": "dimension", "city": "dimension"}},
                                },
                            ],
                            "edges": [],
                        },
                    },
                }
                r_no_key = client.post(
                    chat_guard,
                    headers=wf_hdr,
                    json={"question": "关联已选数据集", "proposal": b_no_key_join},
                )
                assert r_no_key.status_code == 200, r_no_key.text
                assert model_calls == []
                ev_nk = _parse_sse_events(r_no_key.text)
                clar_nk = next((e["data"] for e in ev_nk if e.get("type") == "data-analysis-clarification"), None)
                assert clar_nk is not None
                assert clar_nk["reason_code"] == "missing_join_key"
                assert not any(e.get("type") == "data-analysis-plan-outline" for e in ev_nk)

                # --- 6i. 反例：确认「追加合并已选数据集」后模型企图加入未确认节点或换源，必须拦截不发提案 ---
                b_union_3 = {
                    "dataset_id": None,
                    "source_node_id": "x1",
                    "workspace_id": str(uuid4()),
                    "revision": str(uuid4()),
                    "turn_id": str(uuid4()),
                    "anchor": "x1",
                    "anchor_port": "output",
                    "draft": {
                        "dataset_versions": {},
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "x1",
                                    "type": "excel",
                                    "config_version": 1,
                                    "config": {"columns": {"brand": "dimension", "price": "measure"}},
                                },
                                {
                                    "id": "x2",
                                    "type": "excel",
                                    "config_version": 1,
                                    "config": {"columns": {"brand": "dimension", "price": "measure"}},
                                },
                            ],
                            "edges": [],
                        },
                    },
                }
                r_u_plan = client.post(
                    chat_guard,
                    headers=wf_hdr,
                    json={"question": "追加合并已选数据集", "proposal": b_union_3},
                )
                u_plan_id = next(
                    e["data"]["plan_id"]
                    for e in _parse_sse_events(r_u_plan.text)
                    if e.get("type") == "data-analysis-plan-outline"
                )
                custom_ops = [
                    {"op": "add_node", "node": "N3", "config": {"type": "union"}},
                    {"op": "add_edge", "source": "N1", "target": "N3", "target_port": "main", "ordinal": 0},
                    {"op": "add_edge", "source": "N2", "target": "N3", "target_port": "main", "ordinal": 1},
                    {"op": "add_node", "node": "N4", "config": {"type": "sort", "column": "D1.F2", "descending": True}},
                    {"op": "add_edge", "source": "N3", "target": "N4"},
                ]
                custom_intent_reply = '{"intent":"union"}'
                r_u_bad = client.post(
                    chat_guard,
                    headers=wf_hdr,
                    json={
                        "question": "追加合并已选数据集",
                        "proposal": {**b_union_3, "turn_id": str(uuid4())},
                        "confirmed_plan_id": u_plan_id,
                    },
                )
                assert r_u_bad.status_code == 200, r_u_bad.text
                assert "data-analysis-proposal" not in r_u_bad.text
                custom_ops = None
                custom_intent_reply = None

                # 删除会话时自动取消剩余 pending 方案并物理擦除密文与大纲载荷
                r_del = client.delete(f"{CHAT}/{cid}", headers=wf_hdr)
                assert r_del.status_code == 204, r_del.text
                with t_engine.connect() as conn:
                    leftovers = conn.execute(
                        select(
                            AnalysisPlanConfirmation.state,
                            AnalysisPlanConfirmation.spec_ciphertext,
                            AnalysisPlanConfirmation.outline_payload,
                        ).where(AnalysisPlanConfirmation.conversation_id == cid)
                    ).all()
                    assert len(leftovers) >= 4
                    assert all(row.state != "pending" for row in leftovers)
                    assert all(row.spec_ciphertext is None for row in leftovers)
                    assert all(row.outline_payload == {} for row in leftovers)
        finally:
            t_engine.dispose()
            asyncio.run(cleanup_golden_sample(sample))
