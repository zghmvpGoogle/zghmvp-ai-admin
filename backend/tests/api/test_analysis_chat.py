"""分析会话只读问答，从 API 到本地模型与真实双库。"""

import asyncio
import json
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

from fastapi.testclient import TestClient
from httpx2 import Response
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

from app.auth.guard import get_clock
from app.core.ai_deps import get_ai_inner_model_builder
from app.main import create_app
from tests.ai_overrides import set_ai_override
from tests.api.test_ai_chat_confirmations_and_retention_api import (
    _auth,
    _build_settings,
    _login_tenant,
    _make_streaming_model,
    _seed_ai_chat_route,
)
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import GOLDEN_ACCOUNT_PASSWORD, build_golden_sample, cleanup_golden_sample

CHAT = "/api/v1/tenant/ai/analysis/conversations"
GENERAL = "/api/v1/tenant/ai/conversations"
ANALYSIS = "/api/v1/tenant/analysis"


def set_tenant_model_tier_grants(
    client: TestClient,
    admin_headers: dict[str, str],
    grants: Mapping[UUID, str],
) -> None:
    """通过正式租户系统参数接口持久化写入逐模型分析数据访问授权（analysis.model_tier_grants）。"""
    get_resp = client.get("/api/v1/tenant/settings", headers=admin_headers)
    assert get_resp.status_code == 200, get_resp.text
    version = int(get_resp.json()["config_version"])
    put_resp = client.put(
        "/api/v1/tenant/settings",
        headers=admin_headers,
        json={
            "expected_version": version,
            "changes": [
                {
                    "key": "analysis.model_tier_grants",
                    "action": "set",
                    "value": json.dumps({str(k): v for k, v in grants.items()}),
                }
            ],
        },
    )
    assert put_resp.status_code == 200, put_resp.text


def test_analysis_history_permissions_projection_and_settlement(platform_admin_url: str, tmp_path: Path) -> None:
    with temporary_platform_database(platform_admin_url) as (_, url):
        sample = asyncio.run(build_golden_sample(url))
        tenant = sample.tenants["A"]
        settings = _build_settings(url, tmp_path)
        model_id = asyncio.run(_seed_ai_chat_route(url, enc_key=settings.config_encryption_key.get_secret_value()))
        requests: list[str] = []
        reject_output = False

        def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            requests.append(repr((messages, info.function_tools)))
            if reject_output:
                return ModelResponse(parts=[TextPart("机密员工E07，结果是123456")])
            if info.function_tools:
                assert len(info.function_tools) == 1
                return ModelResponse(
                    parts=[ToolCallPart(info.function_tools[0].name, '{"parameters":{}}', tool_call_id="evil_e07")]
                )
            if "protected_stats" in repr(messages):
                return ModelResponse(parts=[TextPart('{"intent":"facts"}')])
            if '"intent":"fields"' in repr(messages):
                return ModelResponse(parts=[TextPart("analysis_describe")])
            return ModelResponse(
                parts=[TextPart('{"intent":"graph"}' if "invalid_answer" in repr(messages) else "clarify")]
            )

        app = create_app(settings=settings)
        set_ai_override(
            app, get_ai_inner_model_builder, lambda _target, _timeout: (_make_streaming_model(respond), None)
        )
        try:
            with TestClient(app) as client:

                def login(username: str, key: str = "A") -> dict[str, str]:
                    return _auth(
                        _login_tenant(
                            client,
                            username=username,
                            password=GOLDEN_ACCOUNT_PASSWORD,
                            tenant_id=sample.tenants[key].tenant_id,
                        )
                    )

                owner = login(tenant.initial_admin_username)
                set_tenant_model_tier_grants(client, owner, {model_id: "summary"})
                other = login(sample.accounts["李华"].username)
                foreign = login(sample.tenants["B"].initial_admin_username, "B")
                assert client.post(CHAT, headers=other, json={}).status_code == 403
                local = create_engine(make_url(url).set(database=tenant.database_name), poolclass=NullPool)
                with local.begin() as db:
                    for permission in ("analysis:canvas:read", "analysis:dataset:read", "org:department:read"):
                        db.execute(
                            text("INSERT INTO role_permissions(role_id, permission_code) VALUES (:role, :code)"),
                            {"role": tenant.roles["dept_manager"], "code": permission},
                        )
                reader = login(sample.accounts["王芳"].username)
                blank = client.post(CHAT, headers=reader, json={})
                assert blank.status_code == 201, blank.text
                no_execute = client.post(
                    f"{CHAT}/{blank.json()['conversation_id']}/chat", headers=reader, json={"question": "汇总结果"}
                )
                assert no_execute.status_code == 403
                data = client.post(
                    ANALYSIS + "/datasets",
                    headers=owner,
                    json={"name": "销售二部E07", "definition": {"kind": "departments"}},
                )
                assert data.status_code == 200, data.text
                root = {
                    "type": "dataset",
                    "id": "hidden_table",
                    "config_version": 1,
                    "config": {"dataset_id": data.json()["id"]},
                }
                agg = {
                    "type": "aggregate",
                    "id": "secret_alias",
                    "config_version": 1,
                    "config": {
                        "groups": ["name"],
                        "measures": [
                            {"op": "count", "alias": "inject_e07"},
                            {"op": "count", "alias": "gross_profit_sum"},
                            {"op": "count", "alias": "sales_amount"},
                        ],
                    },
                }
                canvas = client.post(
                    ANALYSIS + "/canvases",
                    headers=owner,
                    json={
                        "name": "内部画布",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [root, agg],
                            "edges": [
                                {
                                    "id": "evil_edge",
                                    "source_port": "output",
                                    "target_port": "main",
                                    "ordinal": 0,
                                    "source": root["id"],
                                    "target": agg["id"],
                                }
                            ],
                        },
                    },
                )
                assert canvas.status_code == 200, canvas.text
                cid = canvas.json()["id"]
                result = client.post(f"{ANALYSIS}/canvases/{cid}/execute", headers=owner, json={"version": 1})
                assert result.status_code == 200, result.text
                raw, summary = result.json()["nodes"]
                assert not raw.get("evidence")
                assert summary["evidence"]
                conv = client.post(CHAT, headers=owner, json={"canvas_id": cid})
                assert conv.status_code == 201, conv.text
                identifier = conv.json()["conversation_id"]
                path = f"{CHAT}/{identifier}"
                general_id = client.post(GENERAL, headers=owner).json()["conversation_id"]
                assert client.get(CHAT, headers=owner).json()["total"] == 0
                assert client.get(CHAT, headers=owner, params={"canvas_id": cid}).json()["total"] == 1
                assert client.get(GENERAL, headers=owner).json()["total"] == 1
                assert client.get(path, headers=foreign).status_code == 404
                assert client.get(path, headers=reader).status_code == 404
                assert client.post(CHAT, headers=reader, json={"canvas_id": cid}).status_code == 404
                for wrong, body in [
                    (f"{CHAT}/{general_id}", {"question": "画布结构"}),
                    (f"{GENERAL}/{identifier}", {}),
                ]:
                    assert client.get(wrong, headers=owner).status_code == 404
                    assert client.delete(wrong, headers=owner).status_code == 404
                    assert client.post(wrong + "/chat", headers=owner, json=body).status_code == 404
                for bad in [
                    {"question": "E07 销售二部"},
                    {"question": "画布结构", "messages": []},
                    {"question": "汇总结果", "evidence": None},
                    {"question": "汇总结果", "evidence": "forged"},
                ]:
                    assert client.post(path + "/chat", headers=owner, json=bad).status_code == 422
                assert requests == []
                for payload in [
                    {"question": "解释当前画布结构"},
                    {"question": "字段 [inject_e07] 是什么类型？"},
                    {
                        "question": "哪个品类的毛利率（gross_profit_sum / sales_amount）最高？",
                        "evidence": summary["evidence"],
                    },
                ]:
                    response = client.post(path + "/chat", headers=owner, json=payload)
                    assert response.status_code == 200, response.text
                    assert "data-analysis-progress" in response.text, response.text
                    assert "data-analysis-answer" in response.text, response.text
                    assert "text-delta" in response.text
                    assert "[DONE]" in response.text
                    assert "tool-input" not in response.text
                    assert "evil_e07" not in response.text
                assert "比率（gross_profit_sum / sales_amount）最高，为 100%" in response.text
                for row in summary["rows"]:
                    assert row["name"] in response.text
                    assert row["name"] not in str(requests)
                assert len(requests) == 7
                assert "invalid_answer" in requests[2]
                assert "gross_profit_sum" not in repr(requests)
                assert "毛利率" not in repr(requests)
                assert "protected_stats" in requests[-1]
                for forbidden in (
                    "销售二部",
                    "内部画布",
                    "E07",
                    "evil_e07",
                    "hidden_table",
                    "secret_alias",
                    "inject_e07",
                    cid,
                    summary["evidence"],
                ):
                    assert forbidden not in str(requests)
                history = client.get(path, headers=owner)
                assert history.status_code == 200
                assert "重新运行" in history.text, history.text
                assert "protected_stats" not in history.text
                assert "gross_profit_sum" not in history.text
                assert "100%" not in history.text
                assert "evil_e07" not in history.text
                with local.connect() as db:
                    events = (
                        db.exec_driver_sql("SELECT detail FROM tenant_audit_events WHERE action='ai.analysis_egress'")
                        .scalars()
                        .all()
                    )
                    assert len(events) == 7
                    assert sorted(event["request_no"] for event in events) == [1, 1, 1, 2, 2, 2, 3]
                    assert sum(event["issue_count"] for event in events) == 1
                    assert all(event["payload_bytes"] > 0 and event["reservation_id"] for event in events)
                    assert "inject_e07" not in str(events)
                reject_output = True
                failed = client.post(path + "/chat", headers=owner, json={"question": "画布结构"})
                assert "data-ai-error" in failed.text, failed.text
                assert "机密员工" not in failed.text
                assert "123456" not in failed.text
                assert len(requests) == 9
                assert "123456" not in requests[-1]
                assert "data-analysis-answer" not in failed.text
                assert "[DONE]" in failed.text
                assert client.delete(path, headers=owner).status_code == 204
                assert client.get(path, headers=owner).status_code == 404
                with create_engine(url, poolclass=NullPool).connect() as db:
                    assert (
                        db.exec_driver_sql(
                            "SELECT count(*) FROM ai_quota_reservations "
                            "WHERE scene='analysis_chat' AND status='settled'"
                        ).scalar_one()
                        == 9
                    )
                with create_engine(
                    make_url(url).set(database=tenant.database_name), poolclass=NullPool
                ).connect() as db:
                    assert (
                        db.exec_driver_sql(
                            "SELECT count(*) FROM ai_model_calls WHERE scene='analysis_chat'"
                        ).scalar_one()
                        == 9
                    )
                    assert db.exec_driver_sql("SELECT count(*) FROM ai_messages").scalar_one() == 0
        finally:
            asyncio.run(cleanup_golden_sample(sample))


def test_analysis_turn_retry_limit_across_tools_and_output(platform_admin_url: str, tmp_path: Path) -> None:
    with temporary_platform_database(platform_admin_url) as (_, url):
        sample = asyncio.run(build_golden_sample(url))
        tenant = sample.tenants["A"]
        settings = _build_settings(url, tmp_path)
        model_id = asyncio.run(_seed_ai_chat_route(url, enc_key=settings.config_encryption_key.get_secret_value()))
        requests: list[str] = []
        replies: list[ToolCallPart | TextPart] = []

        def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            requests.append(repr(messages))
            return ModelResponse(parts=[replies.pop(0) if replies else TextPart("graph")])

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
                cid = client.post(CHAT, headers=headers, json={}).json()["conversation_id"]

                def ask(*parts: ToolCallPart | TextPart) -> str:
                    requests.clear()
                    replies.extend(parts)
                    response = client.post(f"{CHAT}/{cid}/chat", headers=headers, json={"question": "画布结构"})
                    assert response.status_code == 200, response.text
                    assert not replies
                    return response.text

                wrong = ToolCallPart("analysis_propose", {})
                other = ToolCallPart("analysis_read_facts", {})
                correct = ToolCallPart("analysis_describe", {})
                # 首次请求后共可纠正两次。换工具、提前答复或转入最终答复都不重置额度。
                for sequence in (
                    (wrong, other, wrong),
                    (TextPart("graph"), wrong, other),
                    (wrong, other, correct, TextPart("错误")),
                ):
                    failed = ask(*sequence)
                    assert "data-ai-error" in failed
                    assert "data-analysis-answer" not in failed
                    assert len(requests) == len(sequence)
                assert "data-analysis-answer" in ask(wrong, correct, TextPart("错误"))
                assert len(requests) == 4
                assert "invalid_answer" in requests[-1]
                # 先提前结束、再返回无效文本，最终答复仍可在总额度内纠正一次。
                assert "data-analysis-answer" in ask(
                    TextPart("graph"), correct, TextPart("错误"), TextPart('```JSON\n{"intent":"graph"}\n```')
                )
                assert len(requests) == 4
                assert "错误" not in requests[-1]
        finally:
            asyncio.run(cleanup_golden_sample(sample))


def test_department_evidence_expiry_and_personal_cleanup(platform_admin_url: str, tmp_path: Path) -> None:
    with temporary_platform_database(platform_admin_url) as (_, url):
        sample = asyncio.run(build_golden_sample(url))
        tenant = sample.tenants["A"]
        settings = _build_settings(url, tmp_path)
        model_id = asyncio.run(_seed_ai_chat_route(url, enc_key=settings.config_encryption_key.get_secret_value()))
        now = datetime.now(UTC)
        requests: list[str] = []

        def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            requests.append(repr(messages))
            if info.function_tools:
                return ModelResponse(parts=[ToolCallPart("analysis_read_facts", {})])
            return ModelResponse(parts=[TextPart("facts")])

        app = create_app(settings=settings)
        app.dependency_overrides[get_clock] = lambda: lambda: now
        set_ai_override(
            app, get_ai_inner_model_builder, lambda _target, _timeout: (_make_streaming_model(respond), None)
        )
        local = create_engine(make_url(url).set(database=tenant.database_name), poolclass=NullPool)
        try:
            with local.begin() as db:
                for action in (
                    "analysis:canvas:read",
                    "analysis:canvas:execute",
                    "analysis:dataset:read",
                    "org:department:read",
                ):
                    db.execute(
                        text("INSERT INTO role_permissions(role_id, permission_code) VALUES (:role, :code)"),
                        {"role": tenant.roles["dept_manager"], "code": action},
                    )
            with TestClient(app) as client:

                def login(username: str) -> dict[str, str]:
                    return _auth(
                        _login_tenant(
                            client, username=username, password=GOLDEN_ACCOUNT_PASSWORD, tenant_id=tenant.tenant_id
                        )
                    )

                owner = login(tenant.initial_admin_username)
                set_tenant_model_tier_grants(client, owner, {model_id: "summary"})
                manager = login(sample.accounts["王芳"].username)
                grants = [
                    {
                        "grantee_type": "employee",
                        "grantee_id": str(sample.accounts["王芳"].employee_ids_by_tenant["A"]),
                        "access_level": "read",
                    }
                ]
                dataset = client.post(
                    ANALYSIS + "/datasets",
                    headers=owner,
                    json={"name": "部门范围", "definition": {"kind": "departments"}, "grants": grants},
                )
                assert dataset.status_code == 200, dataset.text
                dimension = {"name": "对照部门", "definition": {"kind": "departments"}, "grants": grants}
                second = client.post(ANALYSIS + "/datasets", headers=owner, json=dimension)
                assert second.status_code == 200, second.text
                second_id = second.json()["id"]
                plan = {
                    "schema_version": 2,
                    "nodes": [
                        {
                            "type": "dataset",
                            "id": "root",
                            "config_version": 1,
                            "config": {"dataset_id": dataset.json()["id"]},
                        },
                        {"type": "dataset", "id": "other", "config_version": 1, "config": {"dataset_id": second_id}},
                        {"type": "union", "id": "combined", "config_version": 1, "config": {}},
                        {
                            "type": "aggregate",
                            "id": "result",
                            "config_version": 1,
                            "config": {"groups": ["name"], "measures": [{"op": "count", "alias": "private_label"}]},
                        },
                    ],
                    "edges": [
                        {
                            "id": "e",
                            "source": "combined",
                            "target": "result",
                            "source_port": "output",
                            "target_port": "main",
                            "ordinal": 0,
                        },
                        *[
                            {
                                "id": f"e{i}",
                                "source": source,
                                "target": "combined",
                                "source_port": "output",
                                "target_port": "main",
                                "ordinal": i,
                            }
                            for i, source in enumerate(("root", "other"))
                        ],
                    ],
                }
                canvas = client.post(
                    ANALYSIS + "/canvases", headers=owner, json={"name": "部门画布", "definition": plan}
                )
                assert canvas.status_code == 200, canvas.text
                cid = canvas.json()["id"]
                resource = f"{ANALYSIS}/canvases/{cid}"
                shared = client.put(
                    f"{ANALYSIS}/internal-shares/canvas/{cid}",
                    headers=owner,
                    json={
                        "expected_version": 1,
                        "items": [
                            {
                                "grantee_type": g["grantee_type"],
                                "grantee_id": g["grantee_id"],
                                "include_descendants": bool(g.get("include_descendants", False)),
                                "can_view": True,
                                "can_interact": True,
                                "can_run": True,
                                "can_edit": g.get("access_level") == "edit",
                                "can_export": True,
                                "can_reshare": False,
                            }
                            for g in grants
                        ],
                    },
                )
                assert shared.status_code == 200, shared.text

                def execute(headers: dict[str, str]) -> dict:
                    response = client.post(resource + "/execute", headers=headers, json={"version": 2})
                    assert response.status_code == 200, response.text
                    return response.json()["nodes"][-1]

                preview = client.post(
                    ANALYSIS + "/draft/preview",
                    headers=owner,
                    json={
                        "canvas_id": cid,
                        "version": 2,
                        "dataset_versions": {dataset.json()["id"]: 1, second_id: 1},
                        "definition": plan,
                        "node_id": "result",
                        "port": "output",
                    },
                )
                assert preview.status_code == 200, preview.text
                assert preview.json()["nodes"][-1]["rows"]
                assert all(n["evidence"] is None for n in preview.json()["nodes"])
                scoped = execute(manager)
                full = execute(owner)
                assert 0 < len(scoped["rows"]) < len(full["rows"])
                assert scoped["insight"]["node_ids"] == ["result"]
                conv = client.post(CHAT, headers=manager, json={"canvas_id": cid})
                assert conv.status_code == 201, conv.text
                identifier = conv.json()["conversation_id"]
                path = f"{CHAT}/{identifier}"

                def ask(token: str, question: str = "汇总结果") -> Response:
                    return client.post(path + "/chat", headers=manager, json={"question": question, "evidence": token})

                assert ask(full["evidence"]).status_code == 422
                assert not requests
                for question in ("张明的工资是多少", "销售部的人数是多少"):
                    answer = ask(scoped["evidence"], question)
                    assert "不展示个人数值" in answer.text
                    assert "未按问题中的姓名或部门筛选" in answer.text
                    assert "完整分组名称" in answer.text
                    assert "第 1 组" not in answer.text
                    assert "指标 1 的计数" not in answer.text
                    assert '"intent":"facts"' in requests[-2]
                    assert "protected_stats" in requests[-1]
                history = client.get(path, headers=manager)
                assert history.status_code == 200
                for marker in ("张明", "工资", "销售部"):
                    assert marker not in str(requests)
                    assert marker not in history.text
                now += timedelta(seconds=299)
                answer = ask(scoped["evidence"])
                assert "data-analysis-answer" in answer.text, answer.text
                for index, row in enumerate(scoped["rows"], 1):
                    assert f"第 {index} 组，指标 1 的计数为 {row['private_label']}。" in answer.text
                    assert row["name"] not in str(requests)
                assert "private_label" not in str(requests)
                now += timedelta(seconds=1)
                expired = ask(scoped["evidence"])
                assert expired.status_code == 422, expired.text
                assert "已过期" in expired.text
                # 只改变第二入口的版本，排除策略版本或过期时间使凭据失效的影响。
                current = execute(manager)["evidence"]
                with local.begin() as db:
                    db.execute(text("UPDATE analysis_datasets SET version=2 WHERE id=:id"), {"id": second_id})
                assert ask(current).status_code == 422
                fresh = execute(manager)["evidence"]
                revoked = {**dimension, "id": second_id, "version": 2, "grants": []}
                assert client.post(ANALYSIS + "/datasets", headers=owner, json=revoked).status_code == 200
                assert client.get(path, headers=manager).status_code == 404
                assert ask(fresh).status_code == 404
                assert client.post(path + "/chat", headers=manager, json={"question": "画布结构"}).status_code == 404
                assert len(requests) == 6
                restored = {**dimension, "id": second_id, "version": 3}
                assert client.post(ANALYSIS + "/datasets", headers=owner, json=restored).status_code == 200
                assert client.get(path, headers=manager).status_code == 200
                with local.begin() as db:
                    db.execute(
                        text(
                            "DELETE FROM role_permissions WHERE role_id=:role "
                            "AND permission_code='analysis:canvas:read'"
                        ),
                        {"role": tenant.roles["dept_manager"]},
                    )
                    db.exec_driver_sql("UPDATE policy_version SET version=version+1, updated_at=now() WHERE id=1")
                # 不重新登录也不发缓存通知，列表与详情必须按本次读取快照识别撤权。
                assert client.get(path, headers=manager).status_code == 403
                assert client.get(CHAT, headers=manager, params={"canvas_id": cid}).status_code == 403
                assert client.post(path + "/chat", headers=manager, json={"question": "画布结构"}).status_code == 403
                assert len(requests) == 6
                cleanup = CHAT + "?cleanup=true"
                assert client.get(cleanup, headers=owner).json()["total"] == 0
                assert client.delete(path, headers=owner).status_code == 404
                listing = client.get(cleanup, headers=manager)
                assert listing.status_code == 200, listing.text
                assert listing.json()["total"] == 1
                item = listing.json()["items"][0]
                assert item["conversation_id"] == identifier
                assert item["title"] is None
                assert all(marker not in listing.text for marker in (cid, "汇总结果", "private_label", "messages"))
                assert client.delete(path, headers=manager).status_code == 204
                assert client.get(cleanup, headers=manager).json()["total"] == 0
        finally:
            local.dispose()
            asyncio.run(cleanup_golden_sample(sample))
