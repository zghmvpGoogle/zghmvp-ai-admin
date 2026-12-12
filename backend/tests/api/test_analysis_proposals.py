"""真实租户库、受控模型和流终帧一起验收。"""

import asyncio
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo
from sqlalchemy import create_engine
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
from tests.api.test_analysis_chat import ANALYSIS, CHAT
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import GOLDEN_ACCOUNT_PASSWORD, build_golden_sample, cleanup_golden_sample


def test_proposal_decision_and_independent_save(platform_admin_url: str, tmp_path: Path) -> None:
    with temporary_platform_database(platform_admin_url) as (_, url):
        sample = asyncio.run(build_golden_sample(url))
        tenant = sample.tenants["A"]
        settings = _build_settings(url, tmp_path)
        asyncio.run(_seed_ai_chat_route(url, enc_key=settings.config_encryption_key.get_secret_value()))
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
        app.state.ai_inner_model_builder = lambda _target, _timeout: (_make_streaming_model(respond), None)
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
                    "draft": {"dataset_version": 1, "definition": {"schema_version": 2, "nodes": [], "edges": []}},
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
                review = client.post(path, headers=headers, json=inspect)
                assert review.status_code == 200, review.text
                item = review.json()
                assert item["state"] == "ready"
                assert item["output_count"] == 2
                accept = {
                    "action": "accept",
                    "base": base,
                    "proposal_id": item["proposal_id"],
                    "decision_id": str(uuid4()),
                }
                for _ in range(2):
                    accepted = client.post(path, headers=headers, json=accept)
                    assert accepted.json()["state"] == "accepted", accepted.text
                    assert accepted.json()["candidate"] == item["candidate"]
                assert (
                    client.post(path, headers=headers, json={**accept, "decision_id": str(uuid4())}).status_code == 409
                )
                for _ in range(2):
                    receipt = client.post(path, headers=headers, json={**accept, "action": "applied_local"})
                    assert receipt.json()["state"] == "applied_local"
                local = create_engine(make_url(url).set(database=tenant.database_name), poolclass=NullPool)
                with local.connect() as db:
                    assert db.exec_driver_sql("SELECT count(*) FROM analysis_canvases").scalar_one() == 0
                save = {"proposal_id": item["proposal_id"], "definition": item["candidate"], "name": "单独保存"}
                different = {**item["candidate"], "positions": {}}
                refused = client.post(ANALYSIS + "/canvases", headers=headers, json={**save, "definition": different})
                assert refused.status_code == 409
                with local.connect() as db:
                    assert db.exec_driver_sql("SELECT saved_version FROM analysis_proposals").scalar_one() is None
                canvas = client.post(ANALYSIS + "/canvases", headers=headers, json=save)
                assert canvas.status_code == 200, canvas.text
                with local.connect() as db:
                    assert db.exec_driver_sql("SELECT saved_version FROM analysis_proposals").scalar_one() == 1
                    details = (
                        db.exec_driver_sql("SELECT detail FROM tenant_audit_events WHERE action='ai.analysis_proposal'")
                        .scalars()
                        .all()
                    )
                    assert len(details) == 4
                    assert {d["state"] for d in details} == {"ready", "accepted", "applied_local"}
                    assert all(
                        set(d)
                        <= {
                            "run_id",
                            "proposal_id",
                            "state",
                            "digest",
                            "base_digest",
                            "op_count",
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
                operations.pop(1)
                operations.insert(1, {"op": "add_node", "node": "N2", "config": {"type": "output", "display": "table"}})
                base["turn_id"] = str(uuid4())
                assert "data-analysis-proposal" not in client.post(chat, headers=headers, json=query).text
                assert client.post(path, headers=headers, json=inspect).status_code == 404
        finally:
            asyncio.run(cleanup_golden_sample(sample))
