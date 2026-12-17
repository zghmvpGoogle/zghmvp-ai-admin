"""Q2-07 (#382) 端到端验收：多轮上下文与追问（澄清续接、3 轮增量迭代与实算预览、全部 3 类反例）。

覆盖：
1. 澄清续接 + Q18 强制前置确认 + 真实 /draft/preview 实算：
   - 第 1 轮问「门店覆盖率」-> 零模型调用、返回 missing_denominator 澄清并持久化受控上下文；
   - 第 2 轮回复「按城市统计，分母用 target_stores」-> 自动承接上轮缺口，强制先返回 Q18 待确认方案大纲
     （零模型调用、明确披露分子/分母口径与重复采集及定额求和风险，禁止无确认算出伪覆盖率）；
   - 确认方案后仅以批准代号外发模型，生成 aggregate(2 measures) -> post_calc(M1/M2) 提案，经真实
     /draft/preview 验证各城市真实覆盖率计算结果。
2. 3 轮增量迭代 + 跨区域同采集编号隔离去重实算 + union 后禁塞 AND 筛选：
   - 第 1 轮「只看华东区按品牌统计平均价格」-> 直出 2 步提案（data-analysis-context 零明文筛选值）；
   - 第 2 轮「再按采集编号去重并改成折线图」-> 承接华东区+品牌+均价，经 Q18 确认生成 4 步提案，
     真实预览校验华东区按采集编号去重后品牌甲均价 = 30.0；
   - 第 3 轮「把华南区加一条对比分支」（含应用上一轮提案后的合法草稿演进路径）-> 经 Q18 确认生成
     华东/华南双分支 union -> 按 (region, collect_id) 隔离去重 -> 分组汇总 -> 折线图提案，
     真实预览断言两地同采集编号 C001 均保留且华东均价 30.0、华南均价 90.0；
   - 第 4 轮「再筛选价格大于500」-> 严禁将价格并入第 3 个 union 分支，零模型调用返回澄清。
3. 反例 1（跨会话 / 跨账号隔离）：新会话不继承旧会话上下文；他人访问原会话返回 404。
4. 反例 2（零原始行/明文字面值/旧汇总数值残留 + 会话删除与留存清理同步物理清除）：
   - 核对租户库 ai_messages 与 analysis_conversation_contexts 无明文「华东区」「华南区」「门店甲」或旧数值；
   - 手动删除会话与 purge_expired_ai_data 均物理删除 analysis_conversation_contexts 行，保留审计与计量元数据。
5. 反例 3（隐藏绑定字段 / 撤销数据集 / 画布版本变化立即拒绝、自动作废旧上下文且不泄露隐藏列名）：
   - 隐藏第 1 轮绑定列 price 后，第 2 轮追问立即返回 403 PERMISSION_DENIED（context_field_revoked），
     零模型调用、响应体不含 price/价格、上下文密文清空并写入 ai.analysis_context(DENIED) 审计；
   - 画布正式版本升级后，追问立即返回 409 OBJECT_VERSION_CONFLICT（context_baseline_drifted）并作废旧上下文。
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

from fastapi.testclient import TestClient
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from app.auth.tenant_audit import TenantAuditAction
from app.core.ai_deps import get_ai_inner_model_builder
from app.core.config_store import bind_config_store
from app.db.tenant.ai import AiConversation, AiMessage, AiRun, AnalysisConversationContext
from app.db.tenant.audit import TenantAuditEvent
from app.db.tenant.employees import Employee
from app.main import create_app
from app.modules.ai.service import purge_expired_ai_data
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


def _build_q207_ops_from_nl_hints(messages: list[ModelMessage]) -> list[dict[str, Any]]:
    """根据网关实际下发的批准代号片段（支持 wants_ratio / post_calc / 复合去重键）构造合法提案。"""
    user_text = ""
    for msg in messages:
        for part in msg.parts:
            if part.part_kind == "user-prompt" and isinstance(part.content, str):
                user_text = part.content
    fragments = json.loads(user_text)
    hints = next(f for f in fragments if f.get("source") == "nl_plan_hints")
    catalog = next(f for f in fragments if f.get("source") == "catalog")
    existing_nums = [int(k[1:]) for k in catalog["nodes"] if k.startswith("N") and k[1:].isdigit()]
    next_n = max(existing_nums, default=0) + 1

    def alloc() -> str:
        nonlocal next_n
        code = f"N{next_n}"
        next_n += 1
        return code

    ops: list[dict[str, Any]] = []
    d1 = catalog["datasets"][0]
    if d1["roots"]:
        cur = d1["roots"][0]
    else:
        cur = alloc()
        ops.append({"op": "add_node", "node": cur, "config": {"type": "dataset", "dataset": "D1"}})

    def _emit_filters(upstream: str) -> str:
        filters = hints.get("filters") or []
        if not filters:
            return upstream
        if hints.get("filter_combine") == "union" and len(filters) >= 2:
            branch_nodes: list[str] = []
            for flt in filters:
                nid = alloc()
                ops.append(
                    {
                        "op": "add_node",
                        "node": nid,
                        "config": {
                            "type": "filter",
                            "column": flt["column"],
                            "op": flt["op"],
                            "value_code": flt["value_code"],
                        },
                    }
                )
                ops.append({"op": "add_edge", "source": upstream, "target": nid})
                branch_nodes.append(nid)
            u_id = alloc()
            ops.append({"op": "add_node", "node": u_id, "config": {"type": "union"}})
            for idx, b_id in enumerate(branch_nodes):
                ops.append({"op": "add_edge", "source": b_id, "target": u_id, "target_port": "main", "ordinal": idx})
            return u_id
        head = upstream
        for flt in filters:
            nid = alloc()
            ops.append(
                {
                    "op": "add_node",
                    "node": nid,
                    "config": {
                        "type": "filter",
                        "column": flt["column"],
                        "op": flt["op"],
                        "value_code": flt["value_code"],
                    },
                }
            )
            ops.append({"op": "add_edge", "source": head, "target": nid})
            head = nid
        return head

    def _emit_dedup(upstream: str) -> str:
        dedup_keys = hints.get("dedup_keys") or []
        if not dedup_keys:
            return upstream
        d_id = alloc()
        ops.append(
            {
                "op": "add_node",
                "node": d_id,
                "config": {
                    "type": "deduplicate",
                    "keys": dedup_keys,
                    "order_by": hints.get("dedup_order_by") or dedup_keys[0],
                    "descending": bool(hints.get("dedup_descending", False)),
                },
            }
        )
        ops.append({"op": "add_edge", "source": upstream, "target": d_id})
        return d_id

    if hints.get("dedup_before_filter"):
        cur = _emit_dedup(cur)
        cur = _emit_filters(cur)
    else:
        cur = _emit_filters(cur)
        cur = _emit_dedup(cur)

    if hints.get("agg_op"):
        a_id = alloc()
        agg_cfg: dict[str, Any] = {
            "type": "aggregate",
            "groups": hints.get("group_by") or [],
            "operation": hints["agg_op"],
        }
        if hints.get("measure"):
            agg_cfg["column"] = hints["measure"]
        if hints.get("second_agg_op"):
            agg_cfg["second_operation"] = hints["second_agg_op"]
            if hints.get("second_measure"):
                agg_cfg["second_column"] = hints["second_measure"]
        ops.append({"op": "add_node", "node": a_id, "config": agg_cfg})
        ops.append({"op": "add_edge", "source": cur, "target": a_id})
        cur = a_id

    if hints.get("wants_ratio"):
        r_id = alloc()
        ops.append(
            {
                "op": "add_node",
                "node": r_id,
                "config": {"type": "post_calc", "numerator": "M1", "denominator": "M2"},
            }
        )
        ops.append({"op": "add_edge", "source": cur, "target": r_id})
        cur = r_id

    metric_code = "M3" if hints.get("wants_ratio") else "M1"
    if hints.get("sort_descending") is not None:
        s_id = alloc()
        ops.append(
            {
                "op": "add_node",
                "node": s_id,
                "config": {"type": "sort", "column": metric_code, "descending": bool(hints["sort_descending"])},
            }
        )
        ops.append({"op": "add_edge", "source": cur, "target": s_id})
        cur = s_id

    if hints.get("chart_type"):
        c_id = alloc()
        groups = hints.get("group_by") or []
        ops.append(
            {
                "op": "add_node",
                "node": c_id,
                "config": {
                    "type": "chart",
                    "chart_type": hints["chart_type"],
                    "axis": groups[0] if groups else None,
                    "measures": [metric_code],
                },
            }
        )
        ops.append({"op": "add_edge", "source": cur, "target": c_id})
    return ops


def test_q2_07_multi_turn_context_followup_preview_and_all_counterexamples(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    with (
        temporary_platform_database(platform_admin_url) as (_, url),
        _temporary_external_pg_db(
            platform_admin_url,
            db_name=f"ext_q207_{uuid4().hex[:8]}",
            init_sql=[
                (
                    "CREATE TABLE market_quotes ("
                    "collect_id TEXT, region TEXT, city TEXT, brand TEXT, store TEXT, "
                    "price NUMERIC, target_stores NUMERIC)"
                ),
                # 关键边界样本：华东区与华南区均含同一采集编号 C001（各自内部重复），验证跨区隔离去重两地均保留
                (
                    "INSERT INTO market_quotes VALUES "
                    "('C001', '华东区', '上海', '品牌甲', '门店甲', 20, 4), "
                    "('C001', '华东区', '上海', '品牌甲', '门店甲', 20, 4), "
                    "('C002', '华东区', '上海', '品牌甲', '门店乙', 40, 4), "
                    "('C001', '华南区', '广州', '品牌甲', '门店丙', 100, 5), "
                    "('C001', '华南区', '广州', '品牌甲', '门店丙', 100, 5), "
                    "('C003', '华南区', '广州', '品牌甲', '门店丁', 80, 5)"
                ),
            ],
        ) as (biz_host, biz_port, biz_db, biz_user, biz_pass),
    ):
        sample = asyncio.run(build_golden_sample(url))
        tenant = sample.tenants["A"]
        settings = _build_settings(url, tmp_path)
        model_id = asyncio.run(_seed_ai_chat_route(url, enc_key=settings.config_encryption_key.get_secret_value()))

        outbound_payloads: list[str] = []

        def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            for msg in messages:
                outbound_payloads.extend(
                    c for part in msg.parts if isinstance((c := getattr(part, "content", None)), str)
                )
            if info.function_tools:
                ops = _build_q207_ops_from_nl_hints(messages)
                return ModelResponse(parts=[ToolCallPart("analysis_propose", {"operations": ops})])
            return ModelResponse(parts=[TextPart('{"intent":"nl_proposal"}')])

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
                        "code": "q207_market_ro",
                        "name": "Q207市场外部库",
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
                        "name": "Q207市场采价表",
                        "definition": {
                            "kind": "external",
                            "external": {
                                "source_id": source_id,
                                "table": "market_quotes",
                                "person_related": False,
                                "columns": {
                                    "collect_id": "dimension",
                                    "region": "dimension",
                                    "city": "dimension",
                                    "brand": "dimension",
                                    "store": "dimension",
                                    "price": "measure",
                                    "target_stores": "measure",
                                },
                            },
                        },
                    },
                )
                assert r_ds.status_code == 200, r_ds.text
                ds_id = str(r_ds.json()["id"])

                # 授权王芳与李华访问画布与分析对话
                with t_engine.begin() as db:
                    wf_emp_id = db.scalar(select(Employee.id).where(Employee.display_name == "王芳"))
                    lh_emp_id = db.scalar(select(Employee.id).where(Employee.display_name == "李华"))
                    assert wf_emp_id is not None
                    assert lh_emp_id is not None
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

                def _set_wf_field_policies(field_policies: dict[str, str]) -> int:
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
                                    "field_policies": field_policies,
                                    "allowed_operations": ["read", "run", "edit"],
                                    "model_access_level": "summary",
                                }
                            ],
                        },
                    )
                    assert pr.status_code == 200, pr.text
                    return int(client.get(f"{ANALYSIS}/datasets/{ds_id}/policies", headers=admin_hdr).json()["version"])

                full_fields = {
                    "collect_id": "plain",
                    "region": "plain",
                    "city": "plain",
                    "brand": "plain",
                    "store": "plain",
                    "price": "plain",
                    "target_stores": "plain",
                }
                _set_wf_field_policies(full_fields)

                wf_hdr = _auth(
                    _login_tenant(
                        client,
                        username=sample.accounts["王芳"].username,
                        password=GOLDEN_ACCOUNT_PASSWORD,
                        tenant_id=tenant.tenant_id,
                    )
                )
                lh_hdr = _auth(
                    _login_tenant(
                        client,
                        username=sample.accounts["李华"].username,
                        password=GOLDEN_ACCOUNT_PASSWORD,
                        tenant_id=tenant.tenant_id,
                    )
                )
                ds_ver = client.get(f"{ANALYSIS}/datasets", headers=wf_hdr).json()["items"][0]["version"]

                formal_def: dict[str, Any] = {
                    "schema_version": 2,
                    "nodes": [{"id": "root", "type": "dataset", "config_version": 1, "config": {"dataset_id": ds_id}}],
                    "edges": [],
                }
                saved_canvas = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=wf_hdr,
                    json={"name": "Q207多轮画布", "definition": formal_def},
                ).json()
                canvas_id = saved_canvas["id"]
                workspace_id = "00000000-0000-4000-8000-000000000077"

                def make_base(
                    *,
                    ver: int = 1,
                    dataset_ver: int | None = None,
                    definition: dict[str, Any] | None = None,
                    revision: str | None = None,
                    draft_revision: str | None = None,
                ) -> dict[str, Any]:
                    eff_ds_ver = ds_ver if dataset_ver is None else dataset_ver
                    return {
                        "dataset_id": ds_id,
                        "workspace_id": workspace_id,
                        "revision": revision or "00000000-0000-4000-8000-000000000088",
                        "draft_revision": draft_revision,
                        "turn_id": str(uuid4()),
                        "anchor": "root",
                        "anchor_port": "output",
                        "draft": {
                            "canvas_id": canvas_id,
                            "version": ver,
                            "dataset_versions": {ds_id: eff_ds_ver},
                            "definition": definition or formal_def,
                        },
                    }

                def inspect_and_preview(
                    cid: str,
                    base_obj: dict[str, Any],
                    proposal_id: str,
                    target_node_type: str,
                ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
                    rev_resp = client.post(
                        f"{ANALYSIS}/proposals/{cid}",
                        headers=wf_hdr,
                        json={
                            "action": "inspect",
                            "proposal_id": proposal_id,
                            "decision_id": str(uuid4()),
                            "base": base_obj,
                        },
                    )
                    assert rev_resp.status_code == 200, rev_resp.text
                    candidate = rev_resp.json()["candidate"]
                    target_node = next(n for n in candidate["nodes"] if n["type"] == target_node_type)
                    prev_resp = client.post(
                        f"{ANALYSIS}/draft/preview",
                        headers=wf_hdr,
                        json={
                            "canvas_id": canvas_id,
                            "version": base_obj["draft"]["version"],
                            "dataset_versions": base_obj["draft"]["dataset_versions"],
                            "definition": candidate,
                            "node_id": target_node["id"],
                            "port": "output",
                        },
                    )
                    assert prev_resp.status_code == 200, prev_resp.text
                    node_out = next(n for n in prev_resp.json()["nodes"] if n["node_id"] == target_node["id"])
                    return candidate, node_out["rows"]

                # === 场景 1：澄清续接（「门店覆盖率」->「按城市统计，分母用 target_stores」-> Q18 确认 -> 预览） ===
                cid_ratio = client.post(CHAT, headers=wf_hdr, json={"canvas_id": canvas_id}).json()["conversation_id"]
                outbound_payloads.clear()
                r_clar = client.post(
                    f"{CHAT}/{cid_ratio}/chat",
                    headers=wf_hdr,
                    json={"question": "门店覆盖率", "proposal": make_base()},
                )
                assert r_clar.status_code == 200, r_clar.text
                ev_clar = _parse_sse_events(r_clar.text)
                assert len(outbound_payloads) == 0  # 零模型调用
                clar_ev = next(e["data"] for e in ev_clar if e.get("type") == "data-analysis-clarification")
                assert clar_ev["reason_code"] == "missing_denominator"
                ctx_ev1 = next(e["data"] for e in ev_clar if e.get("type") == "data-analysis-context")
                assert ctx_ev1["pending_clarification_reason"] == "missing_denominator"

                # 第 2 轮仅给出「按城市统计，分母用 target_stores」：必须先进入 Q18 待确认方案，禁止未经确认产出伪覆盖率
                b_ratio_plan = make_base()
                r_ratio_plan = client.post(
                    f"{CHAT}/{cid_ratio}/chat",
                    headers=wf_hdr,
                    json={"question": "按城市统计，分母用 target_stores", "proposal": b_ratio_plan},
                )
                assert r_ratio_plan.status_code == 200, r_ratio_plan.text
                ev_rplan = _parse_sse_events(r_ratio_plan.text)
                assert len(outbound_payloads) == 0  # 确认前零模型调用
                assert not any(e.get("type") == "data-analysis-proposal" for e in ev_rplan)
                r_outline = next(e["data"] for e in ev_rplan if e.get("type") == "data-analysis-plan-outline")
                r_warnings = "\n".join(r_outline["risk_warnings"])
                assert "重复采集" in r_warnings
                assert "target_stores" in r_warnings
                assert "求和" in r_warnings
                assert [s["node_type"] for s in r_outline["steps"]] == ["aggregate", "post_calc"]

                # 人工显式确认方案 -> 生成 aggregate + post_calc 提案 -> 真实 /draft/preview 验证计算结果
                b_ratio_confirm = {**b_ratio_plan, "turn_id": str(uuid4())}
                r_ratio_ok = client.post(
                    f"{CHAT}/{cid_ratio}/chat",
                    headers=wf_hdr,
                    json={
                        "question": "确认分析方案并生成提案",
                        "proposal": b_ratio_confirm,
                        "confirmed_plan_id": r_outline["plan_id"],
                    },
                )
                assert r_ratio_ok.status_code == 200, r_ratio_ok.text
                ev_rok = _parse_sse_events(r_ratio_ok.text)
                assert len(outbound_payloads) > 0
                joined_out = "\n".join(outbound_payloads)
                assert "target_stores" not in joined_out
                assert "上海" not in joined_out
                r_prop = next(e["data"] for e in ev_rok if e.get("type") == "data-analysis-proposal")
                _, ratio_rows = inspect_and_preview(cid_ratio, b_ratio_confirm, r_prop["proposal_id"], "post_calc")
                ratio_by_city = {row["city"]: row["ratio"] for row in ratio_rows}
                assert abs(float(ratio_by_city["上海"]) - 0.25) < 1e-6  # 3 / 12
                assert abs(float(ratio_by_city["广州"]) - 0.20) < 1e-6  # 3 / 15

                # === 场景 2：3 轮增量迭代 + 跨区域同采集编号隔离去重真实预览 + union 后禁塞 AND 筛选 ===
                cid_iter = client.post(CHAT, headers=wf_hdr, json={"canvas_id": canvas_id}).json()["conversation_id"]
                outbound_payloads.clear()
                b_t1 = make_base()
                r_t1 = client.post(
                    f"{CHAT}/{cid_iter}/chat",
                    headers=wf_hdr,
                    json={"question": "只看华东区按品牌统计平均价格", "proposal": b_t1},
                )
                assert r_t1.status_code == 200, r_t1.text
                ev_t1 = _parse_sse_events(r_t1.text)
                assert any(e.get("type") == "data-analysis-proposal" for e in ev_t1)
                ctx_t1 = next(e["data"] for e in ev_t1 if e.get("type") == "data-analysis-context")
                assert ctx_t1["turn_count"] == 1
                assert "华东区" not in json.dumps(ctx_t1, ensure_ascii=False)

                # 第 2 轮：「再按采集编号去重并改成折线图」-> 承接华东区 + 品牌 + 平均价格 -> Q18 确认 -> 真实预览
                outbound_payloads.clear()
                b_t2_plan = make_base()
                r_t2_plan = client.post(
                    f"{CHAT}/{cid_iter}/chat",
                    headers=wf_hdr,
                    json={"question": "再按采集编号去重并改成折线图", "proposal": b_t2_plan},
                )
                assert r_t2_plan.status_code == 200, r_t2_plan.text
                ev_t2p = _parse_sse_events(r_t2_plan.text)
                assert len(outbound_payloads) == 0
                t2_outline = next(e["data"] for e in ev_t2p if e.get("type") == "data-analysis-plan-outline")
                assert [s["node_type"] for s in t2_outline["steps"]] == ["filter", "deduplicate", "aggregate", "chart"]

                b_t2_confirm = {**b_t2_plan, "turn_id": str(uuid4())}
                r_t2_ok = client.post(
                    f"{CHAT}/{cid_iter}/chat",
                    headers=wf_hdr,
                    json={
                        "question": "确认分析方案并生成提案",
                        "proposal": b_t2_confirm,
                        "confirmed_plan_id": t2_outline["plan_id"],
                    },
                )
                assert r_t2_ok.status_code == 200, r_t2_ok.text
                ev_t2ok = _parse_sse_events(r_t2_ok.text)
                t2_prop = next(e["data"] for e in ev_t2ok if e.get("type") == "data-analysis-proposal")
                t2_candidate, t2_rows = inspect_and_preview(cid_iter, b_t2_confirm, t2_prop["proposal_id"], "aggregate")
                assert len(t2_rows) == 1
                assert t2_rows[0]["brand"] == "品牌甲"
                assert abs(float(t2_rows[0]["total"]) - 30.0) < 1e-6  # (20 + 40) / 2

                # 将第 2 轮候选写入个人草稿（模拟用户真实应用上一轮提案后再发第 3 轮追问）
                saved_draft = client.put(
                    f"{ANALYSIS}/draft",
                    headers=wf_hdr,
                    json={
                        "canvas_id": canvas_id,
                        "version": 1,
                        "dataset_versions": {ds_id: ds_ver},
                        "definition": t2_candidate,
                    },
                )
                assert saved_draft.status_code == 200, saved_draft.text
                draft_rev = saved_draft.json()["revision"]

                # 第 3 轮：「把华南区加一条对比分支」-> 承接已应用草稿，按 (region, collect_id) 隔离去重并验证两地均保留
                outbound_payloads.clear()
                b_t3_plan = make_base(
                    definition=t2_candidate,
                    revision=draft_rev,
                    draft_revision=draft_rev,
                )
                r_t3_plan = client.post(
                    f"{CHAT}/{cid_iter}/chat",
                    headers=wf_hdr,
                    json={"question": "把华南区加一条对比分支", "proposal": b_t3_plan},
                )
                assert r_t3_plan.status_code == 200, r_t3_plan.text
                ev_t3p = _parse_sse_events(r_t3_plan.text)
                assert len(outbound_payloads) == 0
                t3_outline = next(e["data"] for e in ev_t3p if e.get("type") == "data-analysis-plan-outline")
                assert [s["node_type"] for s in t3_outline["steps"]] == [
                    "filter",
                    "filter",
                    "union",
                    "deduplicate",
                    "aggregate",
                    "chart",
                ]

                b_t3_confirm = {**b_t3_plan, "turn_id": str(uuid4())}
                r_t3_ok = client.post(
                    f"{CHAT}/{cid_iter}/chat",
                    headers=wf_hdr,
                    json={
                        "question": "确认分析方案并生成提案",
                        "proposal": b_t3_confirm,
                        "confirmed_plan_id": t3_outline["plan_id"],
                    },
                )
                assert r_t3_ok.status_code == 200, r_t3_ok.text
                ev_t3ok = _parse_sse_events(r_t3_ok.text)
                t3_prop = next(e["data"] for e in ev_t3ok if e.get("type") == "data-analysis-proposal")
                t3_candidate, _ = inspect_and_preview(cid_iter, b_t3_confirm, t3_prop["proposal_id"], "aggregate")
                # 找到本次新增的 aggregate 节点（带 region、brand 双分组）并真实预览校验华东/华南均保留！
                t3_agg = next(
                    n
                    for n in t3_candidate["nodes"]
                    if n["type"] == "aggregate" and set(n["config"]["groups"]) == {"region", "brand"}
                )
                t3_prev = client.post(
                    f"{ANALYSIS}/draft/preview",
                    headers=wf_hdr,
                    json={
                        "canvas_id": canvas_id,
                        "version": 1,
                        "dataset_versions": {ds_id: ds_ver},
                        "definition": t3_candidate,
                        "node_id": t3_agg["id"],
                        "port": "output",
                    },
                )
                assert t3_prev.status_code == 200, t3_prev.text
                t3_rows = next(n for n in t3_prev.json()["nodes"] if n["node_id"] == t3_agg["id"])["rows"]
                avg_by_region = {(row["region"], row["brand"]): float(row["total"]) for row in t3_rows}
                assert ("华东区", "品牌甲") in avg_by_region
                assert ("华南区", "品牌甲") in avg_by_region
                assert abs(avg_by_region[("华东区", "品牌甲")] - 30.0) < 1e-6  # (20 + 40) / 2
                assert abs(avg_by_region[("华南区", "品牌甲")] - 90.0) < 1e-6  # (100 + 80) / 2

                # 第 4 轮（边界守卫）：已有 union 对比分支时再说「再筛选价格大于500」必须澄清，绝不并入第 3 个并集分支
                outbound_payloads.clear()
                b_t4 = make_base(definition=t2_candidate, revision=draft_rev, draft_revision=draft_rev)
                r_t4 = client.post(
                    f"{CHAT}/{cid_iter}/chat",
                    headers=wf_hdr,
                    json={"question": "再筛选价格大于500", "proposal": b_t4},
                )
                assert r_t4.status_code == 200, r_t4.text
                ev_t4 = _parse_sse_events(r_t4.text)
                assert len(outbound_payloads) == 0
                t4_clar = next(e["data"] for e in ev_t4 if e.get("type") == "data-analysis-clarification")
                assert t4_clar["reason_code"] == "ambiguous_filter_logic"

                # === 反例 1：跨会话 / 跨账号隔离 ===
                cid_other = client.post(CHAT, headers=wf_hdr, json={"canvas_id": canvas_id}).json()["conversation_id"]
                r_cross_conv = client.post(
                    f"{CHAT}/{cid_other}/chat",
                    headers=wf_hdr,
                    json={
                        "question": "把华南区加一条对比分支",
                        "proposal": make_base(definition=t2_candidate, revision=draft_rev, draft_revision=draft_rev),
                    },
                )
                # 新会话没有上下文，绝不可静默继承 cid_iter 的华东区/去重/均价口径
                assert r_cross_conv.status_code in (200, 422)
                if r_cross_conv.status_code == 200:
                    assert not any(
                        e.get("type") in {"data-analysis-proposal", "data-analysis-plan-outline"}
                        for e in _parse_sse_events(r_cross_conv.text)
                    )
                # 他人账号（李华）访问王芳会话返回 404
                r_cross_user = client.post(
                    f"{CHAT}/{cid_iter}/chat",
                    headers=lh_hdr,
                    json={"question": "改成折线图", "proposal": make_base()},
                )
                assert r_cross_user.status_code == 404

                # === 反例 2：DB 零明文业务行/字面值/旧汇总数值残留 + 删除与留存清理物理清除 ===
                with Session(t_engine) as db:
                    msgs = db.scalars(select(AiMessage).where(AiMessage.conversation_id == cid_iter)).all()
                    msg_dump = json.dumps(
                        [{"ui": m.ui_message, "model": m.model_messages} for m in msgs], ensure_ascii=False
                    )
                    for forbidden in ("华东区", "华南区", "门店甲", "门店丙", "90.0"):
                        assert forbidden not in msg_dump
                    ctx_db_row = db.get(AnalysisConversationContext, cid_iter)
                    assert ctx_db_row is not None
                    assert ctx_db_row.context_ciphertext is not None
                    assert b"\xe5\x8d\x8e\xe4\xb8\x9c" not in ctx_db_row.context_ciphertext  # 「华东」密文无明文残留

                # 手动删除会话：物理删除 analysis_conversation_contexts 行，保留元数据与审计
                r_del = client.delete(f"{CHAT}/{cid_iter}", headers=wf_hdr)
                assert r_del.status_code == 204
                with Session(t_engine) as db:
                    assert db.get(AnalysisConversationContext, cid_iter) is None
                    assert db.get(AiConversation, cid_iter) is not None
                    assert (db.scalar(select(func.count(AiRun.id)).where(AiRun.conversation_id == cid_iter)) or 0) >= 1

                # 留存到期清理（purge_expired_ai_data）：物理删除超期会话上下文
                old_ts = datetime.now(UTC) - timedelta(days=90)
                with t_engine.begin() as db:
                    db.execute(
                        text("UPDATE ai_conversations SET last_message_at = :ts, created_at = :ts WHERE id = :cid"),
                        {"ts": old_ts, "cid": cid_ratio},
                    )
                async_t_url = make_url(url).set(drivername="postgresql+psycopg", database=tenant.database_name)

                async def _run_retention() -> None:
                    eng = create_async_engine(async_t_url, poolclass=NullPool)
                    try:
                        factory = async_sessionmaker(eng, expire_on_commit=False)
                        with bind_config_store(app.state.config_store):
                            async with factory() as sess, sess.begin():
                                await purge_expired_ai_data(
                                    sess,
                                    tenant_id=tenant.tenant_id,
                                    effective_audit_cutoff=datetime.now(UTC) - timedelta(days=365),
                                    now=datetime.now(UTC),
                                )
                    finally:
                        await eng.dispose()

                asyncio.run(_run_retention())
                with Session(t_engine) as db:
                    assert db.get(AnalysisConversationContext, cid_ratio) is None

                # === 反例 3：第 1 轮绑定字段被隐藏 -> 第 2 轮追问立即 403 拒绝、不泄露隐藏列名且自动作废旧上下文 ===
                # 丢弃之前个人草稿回到正式版基线
                r_disc = client.delete(
                    f"{ANALYSIS}/draft", headers=wf_hdr, params={"canvas_id": canvas_id, "revision": draft_rev}
                )
                assert r_disc.status_code in (200, 204)

                cid_rev = client.post(CHAT, headers=wf_hdr, json={"canvas_id": canvas_id}).json()["conversation_id"]
                r_rev_t1 = client.post(
                    f"{CHAT}/{cid_rev}/chat",
                    headers=wf_hdr,
                    json={"question": "只看华东区按品牌统计平均价格", "proposal": make_base()},
                )
                assert r_rev_t1.status_code == 200, r_rev_t1.text

                # 管理员策略隐藏 price 列（数据集版本递增）
                old_ds_ver = ds_ver
                ds_ver = _set_wf_field_policies({**full_fields, "price": "hide"})
                outbound_payloads.clear()
                # 3a. 客户端携带最新数据集版本追问 -> 403 context_field_revoked，绝不泄露隐藏列名
                r_rev_t2 = client.post(
                    f"{CHAT}/{cid_rev}/chat",
                    headers=wf_hdr,
                    json={"question": "再按采集编号去重并改成折线图", "proposal": make_base(dataset_ver=ds_ver)},
                )
                assert r_rev_t2.status_code == 403, r_rev_t2.text
                assert r_rev_t2.json()["code"] == "PERMISSION_DENIED"
                assert r_rev_t2.json()["detail"]["reason"] == "context_field_revoked"
                # 严禁在错误响应体泄露已隐藏的列名或中文标签！
                assert "price" not in r_rev_t2.text
                assert "价格" not in r_rev_t2.text
                assert len(outbound_payloads) == 0
                with Session(t_engine) as db:
                    rev_ctx = db.get(AnalysisConversationContext, cid_rev)
                    assert rev_ctx is not None
                    assert rev_ctx.context_ciphertext is None
                    denied_audits = db.scalars(
                        select(TenantAuditEvent).where(
                            TenantAuditEvent.action == TenantAuditAction.AI_ANALYSIS_CONTEXT.value,
                            TenantAuditEvent.target_id == cid_rev,
                            TenantAuditEvent.denied_reason == "context_field_revoked",
                        )
                    ).all()
                    assert len(denied_audits) == 1

                # 3b. 恢复 price 后测试过期数据集版本 -> 409 context_source_version_changed 并作废上下文
                ds_ver = _set_wf_field_policies(full_fields)
                cid_stale_ver = client.post(CHAT, headers=wf_hdr, json={"canvas_id": canvas_id}).json()[
                    "conversation_id"
                ]
                assert (
                    client.post(
                        f"{CHAT}/{cid_stale_ver}/chat",
                        headers=wf_hdr,
                        json={"question": "只看华东区按品牌统计平均价格", "proposal": make_base(dataset_ver=ds_ver)},
                    ).status_code
                    == 200
                )
                prev_ds_ver = ds_ver
                ds_ver = _set_wf_field_policies(full_fields)
                outbound_payloads.clear()
                r_stale_t2 = client.post(
                    f"{CHAT}/{cid_stale_ver}/chat",
                    headers=wf_hdr,
                    json={"question": "改成折线图", "proposal": make_base(dataset_ver=prev_ds_ver)},
                )
                assert r_stale_t2.status_code == 409, r_stale_t2.text
                assert r_stale_t2.json()["detail"]["reason"] == "context_source_version_changed"
                assert len(outbound_payloads) == 0
                with Session(t_engine) as db:
                    stale_ctx = db.get(AnalysisConversationContext, cid_stale_ver)
                    assert stale_ctx is not None
                    assert stale_ctx.context_ciphertext is None
                    assert old_ds_ver < ds_ver

                # 3c. 画布正式版本升级 -> 追问立即 409 context_baseline_drifted 并作废旧上下文
                cid_drift = client.post(CHAT, headers=wf_hdr, json={"canvas_id": canvas_id}).json()["conversation_id"]
                r_d1 = client.post(
                    f"{CHAT}/{cid_drift}/chat",
                    headers=wf_hdr,
                    json={"question": "只看华东区按品牌统计平均价格", "proposal": make_base(dataset_ver=ds_ver)},
                )
                assert r_d1.status_code == 200, r_d1.text

                # 正式保存画布至 version 2
                upd_canvas = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=wf_hdr,
                    json={"id": canvas_id, "version": 1, "name": "Q207多轮画布v2", "definition": formal_def},
                )
                assert upd_canvas.status_code == 200, upd_canvas.text
                outbound_payloads.clear()
                r_d2 = client.post(
                    f"{CHAT}/{cid_drift}/chat",
                    headers=wf_hdr,
                    json={"question": "改成折线图", "proposal": make_base(ver=2, dataset_ver=ds_ver)},
                )
                assert r_d2.status_code == 409, r_d2.text
                assert r_d2.json()["detail"]["reason"] == "context_baseline_drifted"
                assert len(outbound_payloads) == 0
                with Session(t_engine) as db:
                    drift_ctx = db.get(AnalysisConversationContext, cid_drift)
                    assert drift_ctx is not None
                    assert drift_ctx.context_ciphertext is None
        finally:
            t_engine.dispose()
            asyncio.run(cleanup_golden_sample(sample))
