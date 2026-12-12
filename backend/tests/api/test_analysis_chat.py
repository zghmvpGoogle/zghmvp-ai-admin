"""分析会话只读问答，从 API 到本地模型与真实双库。"""

import asyncio
from pathlib import Path

from fastapi.testclient import TestClient
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

from app.main import create_app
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


def test_analysis_history_permissions_projection_and_settlement(platform_admin_url: str, tmp_path: Path) -> None:
    with temporary_platform_database(platform_admin_url) as (_, url):
        sample = asyncio.run(build_golden_sample(url))
        tenant = sample.tenants["A"]
        settings = _build_settings(url, tmp_path)
        asyncio.run(_seed_ai_chat_route(url, enc_key=settings.config_encryption_key.get_secret_value()))
        requests: list[str] = []
        reject_output = False

        def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            requests.append(repr((messages, info.function_tools)))
            if reject_output:
                return ModelResponse(parts=[TextPart("机密员工E07，结果是123456")])
            if info.function_tools:
                assert len(info.function_tools) == 1
                return ModelResponse(parts=[ToolCallPart(info.function_tools[0].name, {}, tool_call_id="evil_e07")])
            return ModelResponse(parts=[TextPart("facts" if "protected_stats" in repr(messages) else "graph")])

        app = create_app(settings=settings)
        app.state.ai_inner_model_builder = lambda _target, _timeout: (_make_streaming_model(respond), None)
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
                    "config": {"groups": ["name"], "measures": [{"op": "count", "alias": "inject_e07"}]},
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
                    {"question": "汇总结果", "evidence": "forged"},
                ]:
                    assert client.post(path + "/chat", headers=owner, json=bad).status_code == 422
                assert requests == []
                for payload in [
                    {"question": "解释当前画布结构"},
                    {"question": "解读本次汇总结果", "evidence": summary["evidence"]},
                ]:
                    response = client.post(path + "/chat", headers=owner, json=payload)
                    assert response.status_code == 200, response.text
                    assert "data-analysis-progress" in response.text, response.text
                    assert "data-analysis-answer" in response.text, response.text
                    assert "text-delta" in response.text
                    assert "[DONE]" in response.text
                    assert "tool-input" not in response.text
                    assert "evil_e07" not in response.text
                assert len(requests) == 4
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
                assert "evil_e07" not in history.text
                with local.connect() as db:
                    events = (
                        db.exec_driver_sql("SELECT detail FROM tenant_audit_events WHERE action='ai.analysis_egress'")
                        .scalars()
                        .all()
                    )
                    assert len(events) == 4
                    assert sorted(event["request_no"] for event in events) == [1, 1, 2, 2]
                    assert all(event["payload_bytes"] > 0 and event["reservation_id"] for event in events)
                    assert "inject_e07" not in str(events)
                reject_output = True
                failed = client.post(path + "/chat", headers=owner, json={"question": "画布结构"})
                assert "data-ai-error" in failed.text, failed.text
                assert "机密员工" not in failed.text
                assert "123456" not in failed.text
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
                        == 5
                    )
                with create_engine(
                    make_url(url).set(database=tenant.database_name), poolclass=NullPool
                ).connect() as db:
                    assert (
                        db.exec_driver_sql(
                            "SELECT count(*) FROM ai_model_calls WHERE scene='analysis_chat'"
                        ).scalar_one()
                        == 5
                    )
                    assert db.exec_driver_sql("SELECT count(*) FROM ai_messages").scalar_one() == 0
        finally:
            asyncio.run(cleanup_golden_sample(sample))
