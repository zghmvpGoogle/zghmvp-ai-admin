"""真实租户库、受控模型和流终帧一起验收。"""

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo
from sqlalchemy import create_engine, event, select
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from app.core.ai_deps import get_ai_inner_model_builder
from app.db.ai_enums import AiRunStatus
from app.db.tenant.ai import AiConversation, AiMessage, AiRun, AnalysisProposal
from app.main import create_app
from app.modules.analysis import validation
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


@pytest.mark.parametrize(
    ("kind", "question"),
    [
        ("join", "关联已选数据集"),
        ("union", "追加合并已选数据集"),
        ("lookup", "查维后按部门统计人数"),
        ("filtered_lookup", "查维后按部门统计人数"),
    ],
)
def test_multi_source_proposal(platform_admin_url: str, tmp_path: Path, kind: str, question: str) -> None:
    with temporary_platform_database(platform_admin_url) as (_, url):
        sample = asyncio.run(build_golden_sample(url))
        tenant = sample.tenants["A"]
        settings = _build_settings(url, tmp_path)
        model_id = asyncio.run(_seed_ai_chat_route(url, enc_key=settings.config_encryption_key.get_secret_value()))
        filtered = kind == "filtered_lookup"
        if filtered:
            kind = "lookup"
        config = {"type": kind}
        if kind != "union":
            config.update(left_key="D1.F1", right_key="D2.F1")
        if kind == "join":
            config["how"] = "left"
        operations = [
            {"op": "add_node", "node": "N3", "config": config},
            *[
                {
                    "op": "add_edge",
                    "source": f"N{i + 1}",
                    "target": "N3",
                    "target_port": "main" if kind == "union" else port,
                    "ordinal": i if kind == "union" else 0,
                }
                for i, port in enumerate(("left", "right"))
            ],
        ]
        if kind == "lookup":
            operations.extend(
                [
                    {
                        "op": "add_node",
                        "node": "N4",
                        "config": {"type": "aggregate", "groups": ["D1.F1"], "operation": "distinct_person"},
                    },
                    {"op": "add_edge", "source": "N3", "target": "N4"},
                ]
            )
        if filtered:
            operations[2]["source"] = "N5"
            operations.extend(
                [
                    {
                        "op": "add_node",
                        "node": "N5",
                        "config": {"type": "filter", "column": "D2.F1", "op": "ne", "parameter": "P1"},
                    },
                    {"op": "add_edge", "source": "N2", "target": "N5"},
                ]
            )
        requests: list[str] = []

        def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            requests.append(repr(messages))
            if info.function_tools:
                return ModelResponse(parts=[ToolCallPart("analysis_propose", {"operations": operations})])
            return ModelResponse(parts=[TextPart(kind)])

        app = create_app(settings=settings)
        set_ai_override(
            app, get_ai_inner_model_builder, lambda _target, _timeout: (_make_streaming_model(respond), None)
        )
        try:
            with TestClient(app) as client:
                headers = _auth(
                    _login_tenant(
                        client,
                        username=tenant.initial_admin_username,
                        password=GOLDEN_ACCOUNT_PASSWORD,
                        tenant_id=tenant.tenant_id,
                    )
                )
                set_tenant_model_tier_grants(client, headers, {model_id: "summary"})
                sources = []
                for index, source in enumerate(("employees" if kind == "lookup" else "departments", "departments")):
                    data = client.post(
                        ANALYSIS + "/datasets",
                        headers=headers,
                        json={"name": f"保密来源{index}", "definition": {"kind": source}},
                    )
                    assert data.status_code == 200, data.text
                    sources.append(data.json()["id"])
                roots = [
                    {"id": f"source{i}", "type": "dataset", "config_version": 1, "config": {"dataset_id": key}}
                    for i, key in enumerate(sources)
                ]
                base = {
                    "dataset_id": sources[0],
                    "workspace_id": str(uuid4()),
                    "revision": str(uuid4()),
                    "turn_id": str(uuid4()),
                    "draft": {
                        "dataset_versions": dict.fromkeys(sources, 1),
                        "parameters": [{"name": "excluded", "kind": "dimension"}] if filtered else [],
                        "definition": {"schema_version": 2, "nodes": roots, "edges": []},
                    },
                }
                cid = client.post(CHAT, headers=headers, json={}).json()["conversation_id"]
                chat = f"{CHAT}/{cid}/chat"
                path = f"{ANALYSIS}/proposals/{cid}"
                query = {"question": question, "proposal": base}
                inspect = {"action": "inspect", "base": base}
                outline_resp = client.post(chat, headers=headers, json=query)
                assert outline_resp.status_code == 200, outline_resp.text
                outline_events = _parse_sse_events(outline_resp.text)
                outline_ev = next(
                    (e["data"] for e in outline_events if e.get("type") == "data-analysis-plan-outline"),
                    None,
                )
                assert outline_ev is not None, outline_events
                assert requests == [], "跨来源复杂任务确认方案前不得提前调用模型"
                response = client.post(
                    chat,
                    headers=headers,
                    json={**query, "confirmed_plan_id": outline_ev["plan_id"]},
                )
                assert "data-analysis-proposal" in response.text, response.text
                assert all(key not in repr(requests) for key in [*sources, "保密来源", "department_name"])
                with patch.object(validation, "run", wraps=validation.run) as isolated:
                    review = client.post(path, headers=headers, json=inspect)
                assert review.status_code == 200, review.text
                assert review.json()["state"] == "ready"
                assert review.json()["output_count"] == (5 if filtered else 4 if kind == "lookup" else 3)
                isolated.assert_called_once()
                assert [p.name for p in isolated.call_args.kwargs["structure_parameters"]] == (
                    ["excluded"] if filtered else []
                )
                views = isolated.call_args.args[2]
                assert {str(key) for key in views} == set(sources)
                assert all(v.frame.is_empty() for v in views.values())
                if filtered:
                    # 同一份模型提案排除销售一部。把两人小组在命中和未命中的部门间移动，
                    # 审阅统计与候选预览均不得暴露小组位置。
                    local = create_engine(make_url(url).set(database=tenant.database_name), poolclass=NullPool)
                    plan = review.json()["candidate"]
                    target = next(n["id"] for n in plan["nodes"] if n["type"] == "aggregate")
                    preview = {
                        **base["draft"],
                        "definition": plan,
                        "node_id": target,
                        "port": "output",
                        "values": {"excluded": "销售一部"},
                    }
                    for small in ("sales_1", "sales_2"):
                        with local.begin() as db:
                            db.exec_driver_sql(
                                "UPDATE employees SET primary_department_id=CASE WHEN id IN "
                                "(SELECT id FROM employees WHERE employee_type='member' ORDER BY id LIMIT 2) "
                                "THEN %s ELSE %s END WHERE employee_type='member'",
                                (tenant.departments[small], tenant.departments["finance"]),
                            )
                        with patch.object(validation, "_load", wraps=validation._load) as load:
                            again = client.post(path, headers=headers, json=inspect)
                        assert again.json() == review.json()
                        assert len(load.await_args_list) == 2
                        assert all(call.kwargs["structure_only"] for call in load.await_args_list)
                        result = client.post(ANALYSIS + "/draft/preview", headers=headers, json=preview)
                        assert result.status_code == 200, result.text
                        summary = result.json()["nodes"][-1]
                        assert summary["node_id"] == preview["node_id"]
                        assert summary["suppressed"]
                        assert summary["small_groups"] == 1
                        assert summary["rows"] == [{"department_name": None, "total": None}]
                # 先令原提案失效，再验证连线缺失时不会发布新提案。
                changed = {"id": sources[1], "version": 1, "name": "对照改名", "definition": {"kind": "departments"}}
                assert client.post(ANALYSIS + "/datasets", headers=headers, json=changed).status_code == 200
                assert client.post(path, headers=headers, json=inspect).json()["state"] == "conflict"
                base["turn_id"] = str(uuid4())
                base["draft"]["dataset_versions"][sources[1]] = 2
                operations.pop(2)
                invalid_outline = client.post(chat, headers=headers, json=query)
                assert invalid_outline.status_code == 200, invalid_outline.text
                invalid_plan = next(
                    e["data"]
                    for e in _parse_sse_events(invalid_outline.text)
                    if e.get("type") == "data-analysis-plan-outline"
                )
                invalid = client.post(
                    chat,
                    headers=headers,
                    json={**query, "confirmed_plan_id": invalid_plan["plan_id"]},
                )
                assert invalid.status_code == 200, invalid.text
                assert "data-analysis-proposal" not in invalid.text
                assert client.post(path, headers=headers, json=inspect).status_code == 404
        finally:
            asyncio.run(cleanup_golden_sample(sample))


def test_bar_proposal_preserves_saved_base_on_tool_retry(platform_admin_url: str, tmp_path: Path) -> None:
    with temporary_platform_database(platform_admin_url) as (_, url):
        sample = asyncio.run(build_golden_sample(url))
        tenant = sample.tenants["A"]
        settings = _build_settings(url, tmp_path)
        model_id = asyncio.run(_seed_ai_chat_route(url, enc_key=settings.config_encryption_key.get_secret_value()))
        requests = []
        # 真实供应商先误调用目录工具。重试从已有入口引出独立分支，使用带来源前缀的字段代号。
        operations = [
            {
                "op": "add_node",
                "node": "N3",
                "config": {"type": "aggregate", "groups": ["D1.F1"], "operation": "count", "display": "table"},
            },
            {"op": "add_edge", "source": "N1", "target": "N3"},
            {
                "op": "add_node",
                "node": "N4",
                "config": {"type": "chart", "chart_type": "bar", "axis": "D1.F1", "measures": ["M1"]},
            },
            {"op": "add_edge", "source": "N3", "target": "N4"},
        ]

        def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            requests.append(repr(messages))
            if len(requests) == 1:
                return ModelResponse(parts=[ToolCallPart("analysis_describe", {"node": "N2"})])
            if info.function_tools:
                return ModelResponse(parts=[ToolCallPart("analysis_propose", {"operations": operations})])
            return ModelResponse(parts=[TextPart('{"intent":"bar"}')])

        app = create_app(settings=settings)
        set_ai_override(
            app, get_ai_inner_model_builder, lambda _target, _timeout: (_make_streaming_model(respond), None)
        )
        try:
            with TestClient(app) as client:
                headers = _auth(
                    _login_tenant(
                        client,
                        username=tenant.initial_admin_username,
                        password=GOLDEN_ACCOUNT_PASSWORD,
                        tenant_id=tenant.tenant_id,
                    )
                )
                set_tenant_model_tier_grants(client, headers, {model_id: "summary"})
                dataset = client.post(
                    ANALYSIS + "/datasets",
                    headers=headers,
                    json={"name": "部门样例", "definition": {"kind": "departments"}},
                ).json()["id"]
                definition = {
                    "schema_version": 2,
                    "nodes": [
                        {"type": "dataset", "id": "root", "config_version": 1, "config": {"dataset_id": dataset}},
                        {
                            "type": "aggregate",
                            "id": "existing",
                            "config_version": 1,
                            "config": {"groups": ["name"], "measures": [{"op": "count", "alias": "original"}]},
                        },
                    ],
                    "edges": [
                        {
                            "id": "edge",
                            "source": "root",
                            "source_port": "output",
                            "target": "existing",
                            "target_port": "main",
                            "ordinal": 0,
                        }
                    ],
                }
                canvas = {"name": "部门画布", "definition": definition}
                saved = client.post(ANALYSIS + "/canvases", headers=headers, json=canvas).json()
                cid = client.post(CHAT, headers=headers, json={"canvas_id": saved["id"]}).json()["conversation_id"]
                base = {
                    "dataset_id": dataset,
                    "workspace_id": str(uuid4()),
                    "revision": str(uuid4()),
                    "turn_id": str(uuid4()),
                    "anchor": "existing",
                    "anchor_port": "output",
                    "draft": {
                        "canvas_id": saved["id"],
                        "version": 1,
                        "dataset_versions": {dataset: 1},
                        "definition": definition,
                    },
                }
                query = {"question": "按部门统计数量，并画柱状图", "proposal": base}
                response = client.post(f"{CHAT}/{cid}/chat", headers=headers, json=query)
                assert '"base_version":1' in response.text, response.text
                assert len(requests) == 3
                assert "invalid_operations" in requests[1]
                assert "original" not in repr(requests)
                inspect = {"action": "inspect", "base": base}
                path = f"{ANALYSIS}/proposals/{cid}"
                review = client.post(path, headers=headers, json=inspect).json()
                assert review["state"] == "ready"
                assert [n["type"] for n in review["candidate"]["nodes"]] == [
                    "dataset",
                    "aggregate",
                    "aggregate",
                    "chart",
                ]
                assert review["candidate"]["edges"][1]["source"] == "root"
                # 图表误连到缺少汇总度量的入口。基线仍有效，只有本轮候选校验失败。
                operations[-1] = {"op": "add_edge", "source": "N1", "target": "N4"}
                invalid = client.post(
                    f"{CHAT}/{cid}/chat",
                    headers=headers,
                    json={**query, "proposal": {**base, "turn_id": str(uuid4())}},
                )
                assert "data-ai-error" in invalid.text
                assert "data-analysis-proposal" not in invalid.text
                local = create_engine(make_url(url).set(database=tenant.database_name), poolclass=NullPool)
                with local.connect() as db:
                    reasons = db.exec_driver_sql(
                        "SELECT finish_reason FROM ai_runs WHERE conversation_id=%s", (cid,)
                    ).scalars()
                    assert sorted(reasons) == ["stop", "validation_failed"]
                assert len(requests) == 5
                # 同一份基线确实被更新时仍须拒绝，不能把旧提案重定向到新版本。
                changed = client.post(
                    ANALYSIS + "/canvases",
                    headers=headers,
                    json={**canvas, "id": saved["id"], "version": 1, "name": "新版"},
                )
                assert changed.status_code == 200, changed.text
                assert client.post(path, headers=headers, json=inspect).json()["state"] == "conflict"
                base["turn_id"] = str(uuid4())
                assert client.post(f"{CHAT}/{cid}/chat", headers=headers, json=query).status_code == 409
                assert len(requests) == 5
        finally:
            asyncio.run(cleanup_golden_sample(sample))


def test_proposal_decision_and_independent_save(platform_admin_url: str, tmp_path: Path) -> None:
    with temporary_platform_database(platform_admin_url) as (_, url):
        sample = asyncio.run(build_golden_sample(url))
        tenant = sample.tenants["A"]
        settings = _build_settings(url, tmp_path)
        model_id = asyncio.run(_seed_ai_chat_route(url, enc_key=settings.config_encryption_key.get_secret_value()))
        requests: list[str] = []
        operations = [
            {"op": "add_node", "node": "N1", "config": {"type": "dataset", "dataset": "D1"}},
            {
                "op": "add_node",
                "node": "N2",
                "config": {"type": "aggregate", "groups": ["F1"], "operation": "distinct_person"},
            },
            {"op": "add_edge", "source": "N1", "target": "N2"},
        ]

        def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            requests.append(repr((messages, info.function_tools)))
            if info.function_tools:
                assert [tool.name for tool in info.function_tools] == ["analysis_propose"]
                return ModelResponse(
                    parts=[
                        ToolCallPart("analysis_propose", {"operations": operations}, tool_call_id=f"secret_{n}")
                        for n in range(2)
                    ]
                )
            return ModelResponse(parts=[TextPart("summary")])

        app = create_app(settings=settings)
        set_ai_override(
            app, get_ai_inner_model_builder, lambda _target, _timeout: (_make_streaming_model(respond), None)
        )
        try:
            with TestClient(app) as client:
                headers = _auth(
                    _login_tenant(
                        client,
                        username=tenant.initial_admin_username,
                        password=GOLDEN_ACCOUNT_PASSWORD,
                        tenant_id=tenant.tenant_id,
                    )
                )
                set_tenant_model_tier_grants(client, headers, {model_id: "summary"})
                data = client.post(
                    ANALYSIS + "/datasets",
                    headers=headers,
                    json={"name": "机密甲部", "definition": {"kind": "employees"}},
                )
                assert data.status_code == 200, data.text
                dataset = data.json()["id"]
                cid = client.post(CHAT, headers=headers, json={}).json()["conversation_id"]
                path = f"{ANALYSIS}/proposals/{cid}"
                base = {
                    "dataset_id": dataset,
                    "workspace_id": str(uuid4()),
                    "revision": str(uuid4()),
                    "turn_id": str(uuid4()),
                    "initial_version": 1,
                    "draft": {"dataset_versions": {}, "definition": {"schema_version": 2, "nodes": [], "edges": []}},
                }
                query = {"question": "按部门统计人数", "proposal": base}
                chat = f"{CHAT}/{cid}/chat"
                response = client.post(chat, headers=headers, json=query)
                assert response.text.count('"data-analysis-proposal"') == 1, response.text
                assert client.post(chat, headers=headers, json=query).status_code == 409
                assert len(requests) == 2
                for secret in ["机密甲部", dataset, cid, "department_name", "secret_", "按部门统计人数"]:
                    assert secret not in repr(requests)
                inspect = {"action": "inspect", "base": base}
                # 统计必须启动隔离进程。启动失败既不能在主进程降级，也不应把提案永久标为冲突。
                with patch("app.engine.analytics.isolation.subprocess.Popen", side_effect=OSError):
                    unavailable = client.post(path, headers=headers, json=inspect)
                assert unavailable.status_code == 503, unavailable.text
                assert unavailable.json()["code"] == "ANALYSIS_ISOLATION"
                review = client.post(path, headers=headers, json=inspect)
                assert review.status_code == 200, review.text
                item = review.json()
                assert item["state"] == "ready"
                assert item["output_count"] == 2
                assert item["column_count"] == 3
                accept = {
                    "action": "accept",
                    "base": base,
                    "proposal_id": item["proposal_id"],
                    "decision_id": str(uuid4()),
                }
                platform = create_engine(url, poolclass=NullPool)
                with platform.begin() as db:
                    plan_id, limit = db.exec_driver_sql(
                        "SELECT p.id, p.ai_monthly_token_quota FROM plans p JOIN tenants t ON p.id=t.plan_id "
                        "WHERE t.id=%s",
                        (tenant.tenant_id,),
                    ).one()
                    db.exec_driver_sql("UPDATE plans SET ai_monthly_token_quota=0 WHERE id=%s", (plan_id,))
                denied = client.post(path, headers=headers, json=accept)
                assert denied.status_code == 403, denied.text
                assert client.post(path, headers=headers, json=inspect).json()["state"] == "ready"
                with platform.begin() as db:
                    db.exec_driver_sql("UPDATE plans SET ai_monthly_token_quota=%s WHERE id=%s", (limit, plan_id))
                for _ in range(2):
                    accepted = client.post(path, headers=headers, json=accept)
                    assert accepted.json()["state"] == "accepted", accepted.text
                    assert accepted.json()["candidate"] == item["candidate"]
                assert (
                    client.post(path, headers=headers, json={**accept, "decision_id": str(uuid4())}).status_code == 409
                )
                local = create_engine(make_url(url).set(database=tenant.database_name), poolclass=NullPool)
                with local.connect() as db:
                    assert db.exec_driver_sql("SELECT count(*) FROM analysis_canvases").scalar_one() == 0
                save = {"proposal_id": item["proposal_id"], "definition": item["candidate"], "name": "单独保存"}
                # 未送达回执、当前会话不可见和内容不一致均只拒绝关联，不能阻断正式保存。
                for proposal_id, name in [(item["proposal_id"], "缺少回执"), (str(uuid4()), "提案不可见")]:
                    saved = client.post(
                        ANALYSIS + "/canvases", headers=headers, json={**save, "proposal_id": proposal_id, "name": name}
                    )
                    assert saved.status_code == 200, saved.text
                for _ in range(2):
                    receipt = client.post(path, headers=headers, json={**accept, "action": "applied_local"})
                    assert receipt.json()["state"] == "applied_local"
                different = {**item["candidate"], "positions": {}}
                saved = client.post(
                    ANALYSIS + "/canvases", headers=headers, json={**save, "definition": different, "name": "内容不同"}
                )
                assert saved.status_code == 200, saved.text
                with local.connect() as db:
                    assert db.exec_driver_sql("SELECT saved_version FROM analysis_proposals").scalar_one() is None
                canvas = client.post(ANALYSIS + "/canvases", headers=headers, json=save)
                assert canvas.status_code == 200, canvas.text
                duplicate = client.post(ANALYSIS + "/canvases", headers=headers, json={**save, "name": "另存副本"})
                assert duplicate.status_code == 200, duplicate.text
                with local.connect() as db:
                    linked = db.exec_driver_sql("SELECT saved_canvas_id, saved_version FROM analysis_proposals").one()
                    assert (str(linked.saved_canvas_id), linked.saved_version) == (canvas.json()["id"], 1)
                    details = (
                        db.exec_driver_sql("SELECT detail FROM tenant_audit_events WHERE action='ai.analysis_proposal'")
                        .scalars()
                        .all()
                    )
                    assert len(details) == 8
                    assert sorted(d["failure_code"] for d in details if "failure_code" in d) == [
                        "save_link_mismatch",
                        "save_link_mismatch",
                        "save_link_mismatch",
                        "save_link_unavailable",
                    ]
                    assert [d["canvas_id"] for d in details if "new_version" in d] == [canvas.json()["id"]]
                    assert {d["state"] for d in details if "state" in d} == {"ready", "accepted", "applied_local"}
                    assert all(
                        set(d)
                        <= {
                            "run_id",
                            "proposal_id",
                            "state",
                            "digest",
                            "base_digest",
                            "op_count",
                            "failure_code",
                            "new_version",
                            "canvas_id",
                        }
                        for d in details
                    )
                    assert all(
                        s not in repr(details) for s in ["机密甲部", "department_name", "按部门统计人数", dataset]
                    )
                base["turn_id"] = str(uuid4())
                assert "data-analysis-proposal" in client.post(chat, headers=headers, json=query).text
                next_item = client.post(path, headers=headers, json=inspect).json()
                base["revision"] = str(uuid4())
                conflict = client.post(path, headers=headers, json={**accept, "proposal_id": next_item["proposal_id"]})
                assert conflict.json()["state"] == "conflict"
                assert not conflict.json()["candidate"]
                for action, state in [("reject", "rejected"), ("cancel", "cancelled"), ("accept", "expired")]:
                    base["turn_id"] = str(uuid4())
                    assert "data-analysis-proposal" in client.post(chat, headers=headers, json=query).text
                    proposal_id = client.post(path, headers=headers, json=inspect).json()["proposal_id"]
                    decision = {**accept, "proposal_id": proposal_id, "action": action}
                    if state == "expired":
                        with local.begin() as db:
                            db.exec_driver_sql("UPDATE analysis_proposals SET expires_at=now() WHERE state='ready'")
                    assert client.post(path, headers=headers, json=decision).json()["state"] == state
                    assert client.post(path, headers=headers, json=inspect).json()["candidate"] is None
                # 合法汇总不能掩盖另一支逐人排序后绕过部门保护的计数。
                operations.extend(
                    [
                        {
                            "op": "add_node",
                            "node": "N3",
                            "config": {"type": "sort", "column": "F1", "descending": True},
                        },
                        {
                            "op": "add_node",
                            "node": "N4",
                            "config": {"type": "aggregate", "groups": [], "operation": "count"},
                        },
                        {"op": "add_edge", "source": "N1", "target": "N3"},
                        {"op": "add_edge", "source": "N3", "target": "N4"},
                    ]
                )
                base["turn_id"] = str(uuid4())
                before = len(requests)
                bypass = client.post(chat, headers=headers, json=query)
                assert bypass.status_code == 200, bypass.text
                assert len(requests) == before + 2, bypass.text
                assert "data-analysis-proposal" not in bypass.text
                assert client.post(path, headers=headers, json=inspect).status_code == 404
                del operations[3:]
                operations.pop(1)
                operations.insert(1, {"op": "add_node", "node": "N2", "config": {"type": "output", "display": "table"}})
                base["turn_id"] = str(uuid4())
                assert "data-analysis-proposal" not in client.post(chat, headers=headers, json=query).text
                assert client.post(path, headers=headers, json=inspect).status_code == 404
        finally:
            asyncio.run(cleanup_golden_sample(sample))


def test_proposal_commit_failure_rolls_back_answer_and_allows_retry(platform_admin_url: str, tmp_path: Path) -> None:
    """提案已写入但整轮尚未提交时中断，同一轮重试应只发布一份可回放的结果。"""
    with temporary_platform_database(platform_admin_url) as (_, url):
        sample = asyncio.run(build_golden_sample(url))
        tenant = sample.tenants["A"]
        local = create_engine(make_url(url).set(database=tenant.database_name), poolclass=NullPool)
        try:
            settings = _build_settings(url, tmp_path)
            model_id = asyncio.run(_seed_ai_chat_route(url, enc_key=settings.config_encryption_key.get_secret_value()))
            app = create_app(settings=settings)

            def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
                if not info.function_tools:
                    return ModelResponse(parts=[TextPart("summary")])
                operations = [
                    {"op": "add_node", "node": "N1", "config": {"type": "dataset", "dataset": "D1"}},
                    {
                        "op": "add_node",
                        "node": "N2",
                        "config": {"type": "aggregate", "groups": ["F1"], "operation": "distinct_person"},
                    },
                    {"op": "add_edge", "source": "N1", "target": "N2"},
                ]
                return ModelResponse(parts=[ToolCallPart("analysis_propose", {"operations": operations})])

            set_ai_override(
                app, get_ai_inner_model_builder, lambda _target, _timeout: (_make_streaming_model(respond), None)
            )
            with TestClient(app) as client:
                headers = _auth(
                    _login_tenant(
                        client,
                        username=tenant.initial_admin_username,
                        password=GOLDEN_ACCOUNT_PASSWORD,
                        tenant_id=tenant.tenant_id,
                    )
                )
                set_tenant_model_tier_grants(client, headers, {model_id: "summary"})
                data = client.post(
                    ANALYSIS + "/datasets",
                    headers=headers,
                    json={"name": "事务样例", "definition": {"kind": "employees"}},
                )
                assert data.status_code == 200, data.text
                cid = UUID(client.post(CHAT, headers=headers, json={}).json()["conversation_id"])
                turn_id = uuid4()
                query = {
                    "question": "按部门统计人数",
                    "proposal": {
                        "dataset_id": data.json()["id"],
                        "workspace_id": str(uuid4()),
                        "revision": str(uuid4()),
                        "turn_id": str(turn_id),
                        "initial_version": 1,
                        "draft": {
                            "dataset_versions": {},
                            "definition": {"schema_version": 2, "nodes": [], "edges": []},
                        },
                    },
                }
                path = f"{CHAT}/{cid}/chat"
                proposal = select(AnalysisProposal.id).where(
                    AnalysisProposal.conversation_id == cid, AnalysisProposal.turn_id == turn_id
                )
                history = select(AiMessage.seq, AiMessage.run_id).where(AiMessage.conversation_id == cid)
                runs = select(AiRun.id, AiRun.status).where(AiRun.conversation_id == cid)
                attempted: list[UUID] = []

                def fail_commit(session: Session) -> None:
                    for row in session.dirty:
                        if (
                            isinstance(row, AiRun)
                            and row.conversation_id == cid
                            and row.status is AiRunStatus.COMPLETED
                        ):
                            with session.no_autoflush:
                                assert session.scalar(proposal) is not None
                                assert session.execute(history).one() == (1, row.id)
                            attempted.append(row.id)
                            raise RuntimeError("模拟整轮提交失败")

                event.listen(Session, "before_commit", fail_commit)
                try:
                    failed = client.post(path, headers=headers, json=query)
                finally:
                    event.remove(Session, "before_commit", fail_commit)
                assert len(attempted) == 1
                assert failed.status_code == 200
                assert "data-ai-error" in failed.text
                assert "data-analysis-proposal" not in failed.text
                assert "data-analysis-answer" not in failed.text
                assert "模拟整轮提交失败" not in failed.text
                with local.connect() as db:
                    assert db.scalar(proposal) is None
                    assert db.execute(history).first() is None
                    assert db.execute(runs).one() == (attempted[0], AiRunStatus.FAILED)
                    assert db.execute(
                        select(AiConversation.active_run_id, AiConversation.active_run_lease_until).where(
                            AiConversation.id == cid
                        )
                    ).one() == (None, None)

                retried = client.post(path, headers=headers, json=query)
                assert retried.status_code == 200, retried.text
                events = [
                    item
                    for item in _parse_sse_events(retried.text)
                    if item.get("type") in {"data-analysis-proposal", "data-analysis-answer", "data-ai-error"}
                ]
                assert [item["type"] for item in events] == ["data-analysis-proposal", "data-analysis-answer"]
                new_id = UUID(events[1]["data"]["run_id"])
                assert new_id != attempted[0]
                assert UUID(events[0]["data"]["turn_id"]) == turn_id
                with local.connect() as db:
                    assert db.execute(proposal).scalar_one() == UUID(events[0]["data"]["proposal_id"])
                    assert db.execute(history).one() == (1, new_id)
                    assert dict(db.execute(runs).all()) == {
                        attempted[0]: AiRunStatus.FAILED,
                        new_id: AiRunStatus.COMPLETED,
                    }
        finally:
            local.dispose()
            asyncio.run(cleanup_golden_sample(sample))


def test_department_summary_and_bar_reject_non_department_external_and_keep_valid_sources(
    platform_admin_url: str, tmp_path: Path
) -> None:
    """非涉人外表首维不是部门时拒绝按部门提案，保留员工、部门、涉人工号映射表，且纯文件不挂靠无关数据集。"""
    ext_db_name = f"ext_ai_group_{uuid4().hex[:10]}"
    with (
        temporary_platform_database(platform_admin_url) as (_, url),
        _temporary_external_pg_db(
            platform_admin_url,
            db_name=ext_db_name,
            init_sql=[
                (
                    "CREATE TABLE market_quotes "
                    "(dept_id TEXT NOT NULL, brand TEXT NOT NULL, price NUMERIC(10, 2) NOT NULL)"
                ),
                "CREATE TABLE staff_metrics (emp_no TEXT NOT NULL, score NUMERIC(10, 2) NOT NULL)",
            ],
        ) as (biz_host, biz_port, biz_db, biz_user, biz_pass),
    ):
        sample = asyncio.run(build_golden_sample(url))
        tenant = sample.tenants["A"]
        settings = _build_settings(url, tmp_path)
        model_id = asyncio.run(_seed_ai_chat_route(url, enc_key=settings.config_encryption_key.get_secret_value()))
        requests: list[str] = []
        current_intent = "summary"
        current_operations: list[dict[str, Any]] = []

        def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            requests.append(repr(messages))
            if info.function_tools:
                return ModelResponse(parts=[ToolCallPart("analysis_propose", {"operations": current_operations})])
            return ModelResponse(parts=[TextPart(current_intent)])

        app = create_app(settings=settings)
        set_ai_override(
            app, get_ai_inner_model_builder, lambda _target, _timeout: (_make_streaming_model(respond), None)
        )
        try:
            with TestClient(app) as client:
                headers = _auth(
                    _login_tenant(
                        client,
                        username=tenant.initial_admin_username,
                        password=GOLDEN_ACCOUNT_PASSWORD,
                        tenant_id=tenant.tenant_id,
                    )
                )
                set_tenant_model_tier_grants(client, headers, {model_id: "summary"})
                ds = client.post(
                    "/api/v1/tenant/data-sources",
                    headers=headers,
                    json={
                        "code": "market_ro",
                        "name": "市场只读库",
                        "db_kind": "postgresql",
                        "host": biz_host,
                        "port": biz_port,
                        "database_name": biz_db,
                        "schema_name": "public",
                        "username": biz_user,
                        "password": biz_pass,
                        "ssl_mode": "disable",
                        "allowed_tables": ["market_quotes", "staff_metrics"],
                    },
                )
                assert ds.status_code == 201, ds.text
                source_id = str(ds.json()["id"])

                def create_dataset(name: str, definition: dict[str, Any]) -> str:
                    created = client.post(
                        ANALYSIS + "/datasets",
                        headers=headers,
                        json={"name": name, "definition": definition},
                    )
                    assert created.status_code == 200, created.text
                    return str(created.json()["id"])

                brand_external = create_dataset(
                    "市场报价外表",
                    {
                        "kind": "external",
                        "external": {
                            "source_id": source_id,
                            "table": "market_quotes",
                            "department_id_column": "dept_id",
                            "person_related": False,
                            "columns": {"brand": "dimension", "price": "measure"},
                        },
                    },
                )
                staff_external = create_dataset(
                    "员工工号外表",
                    {
                        "kind": "external",
                        "external": {
                            "source_id": source_id,
                            "table": "staff_metrics",
                            "employee_no_column": "emp_no",
                            "person_related": True,
                            "columns": {"score": "measure"},
                        },
                    },
                )
                employees_ds = create_dataset("在职员工", {"kind": "employees"})
                departments_ds = create_dataset("组织部门", {"kind": "departments"})

                cid = client.post(CHAT, headers=headers, json={}).json()["conversation_id"]
                chat = f"{CHAT}/{cid}/chat"
                review_path = f"{ANALYSIS}/proposals/{cid}"

                def build_ops(
                    group_ref: str, *, operation: str, include_bar: bool, existing_root: bool = False
                ) -> list[dict[str, Any]]:
                    ops: list[dict[str, Any]] = []
                    if not existing_root:
                        ops.append({"op": "add_node", "node": "N1", "config": {"type": "dataset", "dataset": "D1"}})
                    ops.extend(
                        [
                            {
                                "op": "add_node",
                                "node": "N2",
                                "config": {"type": "aggregate", "groups": [group_ref], "operation": operation},
                            },
                            {"op": "add_edge", "source": "N1", "target": "N2"},
                        ]
                    )
                    if include_bar:
                        ops.extend(
                            [
                                {
                                    "op": "add_node",
                                    "node": "N3",
                                    "config": {
                                        "type": "chart",
                                        "chart_type": "bar",
                                        "axis": group_ref,
                                        "measures": ["M1"],
                                    },
                                },
                                {"op": "add_edge", "source": "N2", "target": "N3"},
                            ]
                        )
                    return ops

                def make_base(dataset_id: str, *, existing_root: bool = False) -> dict[str, Any]:
                    if existing_root:
                        return {
                            "dataset_id": dataset_id,
                            "workspace_id": str(uuid4()),
                            "revision": str(uuid4()),
                            "turn_id": str(uuid4()),
                            "anchor": "root",
                            "anchor_port": "output",
                            "draft": {
                                "dataset_versions": {dataset_id: 1},
                                "definition": {
                                    "schema_version": 2,
                                    "nodes": [
                                        {
                                            "id": "root",
                                            "type": "dataset",
                                            "config_version": 1,
                                            "config": {"dataset_id": dataset_id},
                                        }
                                    ],
                                    "edges": [],
                                },
                            },
                        }
                    return {
                        "dataset_id": dataset_id,
                        "workspace_id": str(uuid4()),
                        "revision": str(uuid4()),
                        "turn_id": str(uuid4()),
                        "initial_version": 1,
                        "draft": {
                            "dataset_versions": {},
                            "definition": {"schema_version": 2, "nodes": [], "edges": []},
                        },
                    }

                # 1. 员工、部门与涉人工号映射表均具备真实部门维度：summary/bar 合法流程保持可用且分组列名准确。
                valid_cases = (
                    (
                        employees_ds,
                        "F1",
                        "distinct_person",
                        "department_name",
                        "按部门统计人数",
                        "按部门统计人数并画柱状图",
                    ),
                    (
                        departments_ds,
                        "F1",
                        "count",
                        "name",
                        "按部门统计数量",
                        "按部门统计数量并画柱状图",
                    ),
                    (
                        staff_external,
                        "F2",
                        "distinct_person",
                        "department_name",
                        "按部门统计人数",
                        "按部门统计人数并画柱状图",
                    ),
                )
                for dataset_id, group_ref, operation, expected_group, summary_q, bar_q in valid_cases:
                    for intent, question in (("summary", summary_q), ("bar", bar_q)):
                        current_intent = intent
                        current_operations = build_ops(group_ref, operation=operation, include_bar=intent == "bar")
                        base = make_base(dataset_id)
                        resp = client.post(chat, headers=headers, json={"question": question, "proposal": base})
                        assert resp.status_code == 200, resp.text
                        assert "data-analysis-proposal" in resp.text, resp.text
                        review = client.post(review_path, headers=headers, json={"action": "inspect", "base": base})
                        assert review.status_code == 200, review.text
                        item = review.json()
                        assert item["state"] == "ready"
                        agg = next(n for n in item["candidate"]["nodes"] if n["type"] == "aggregate")
                        assert agg["config"]["groups"] == [expected_group]
                        if intent == "bar":
                            chart = next(n for n in item["candidate"]["nodes"] if n["type"] == "chart")
                            assert chart["config"]["axis"] == expected_group

                # 2. 纯 Excel 画布草稿不得挂靠后台无关数据集发起提案。
                excel_base = {
                    "dataset_id": departments_ds,
                    "workspace_id": str(uuid4()),
                    "revision": str(uuid4()),
                    "turn_id": str(uuid4()),
                    "draft": {
                        "dataset_versions": {},
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "file",
                                    "type": "excel",
                                    "config_version": 1,
                                    "config": {"columns": {"brand": "dimension", "price": "measure"}},
                                }
                            ],
                            "edges": [],
                        },
                    },
                }
                requests.clear()
                excel_resp = client.post(
                    chat, headers=headers, json={"question": "按部门统计数量并画柱状图", "proposal": excel_base}
                )
                assert excel_resp.status_code == 422, excel_resp.text
                assert requests == []

                # 3. 非涉人外表首维为 brand（无真实部门维度）：summary/bar 直接提问必须拒绝，不得把 brand 冒充部门。
                for intent, question, existing_root in (
                    ("summary", "按部门统计数量", False),
                    ("bar", "按部门统计数量并画柱状图", True),
                ):
                    requests.clear()
                    current_intent = intent
                    current_operations = build_ops(
                        "F1", operation="count", include_bar=intent == "bar", existing_root=existing_root
                    )
                    base = make_base(brand_external, existing_root=existing_root)
                    resp = client.post(chat, headers=headers, json={"question": question, "proposal": base})
                    assert resp.status_code == 422, resp.text
                    assert resp.json()["code"] == "VALIDATION_FAILED"
                    assert requests == []
                    inspect_resp = client.post(review_path, headers=headers, json={"action": "inspect", "base": base})
                    assert inspect_resp.status_code == 404
        finally:
            asyncio.run(cleanup_golden_sample(sample))
