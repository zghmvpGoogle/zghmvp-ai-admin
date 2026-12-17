"""用本地模型走完候选生成、复核、正式保存和作者确认。"""

import asyncio
from copy import deepcopy
from pathlib import Path
from unittest.mock import DEFAULT, patch
from uuid import uuid4

from fastapi.testclient import TestClient
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

from app.core.ai_deps import get_ai_inner_model_builder
from app.engine.analytics.plan import digest
from app.main import create_app
from app.modules.analysis import proposal_service
from tests.ai_overrides import set_ai_override
from tests.api.test_ai_chat_confirmations_and_retention_api import (
    _auth,
    _build_settings,
    _login_tenant,
    _make_streaming_model,
    _seed_ai_chat_route,
)
from tests.api.test_analysis_chat import ANALYSIS, CHAT, set_tenant_model_tier_grants
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import GOLDEN_ACCOUNT_PASSWORD, build_golden_sample, cleanup_golden_sample


def test_code_drafts_and_authorization(platform_admin_url: str, tmp_path: Path) -> None:
    with temporary_platform_database(platform_admin_url) as (_, url):
        sample = asyncio.run(build_golden_sample(url))
        tenant = sample.tenants["A"]
        settings = _build_settings(url, tmp_path)
        model_id = asyncio.run(_seed_ai_chat_route(url, enc_key=settings.config_encryption_key.get_secret_value()))
        requests: list[str] = []
        intent = "sql_count"
        code = "SELECT F1, count(*) FROM dataset GROUP BY F1"

        def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            requests.append(repr((messages, info.function_tools)))
            if info.function_tools:
                tool = "analysis_draft_" + intent.split("_")[0]
                assert [t.name for t in info.function_tools] == [tool]
                return ModelResponse(parts=[ToolCallPart(tool, {"code": code})])
            return ModelResponse(parts=[TextPart(intent)])

        app = create_app(settings=settings)
        set_ai_override(
            app, get_ai_inner_model_builder, lambda _target, _timeout: (_make_streaming_model(respond), None)
        )
        local = create_engine(make_url(url).set(database=tenant.database_name), poolclass=NullPool)
        try:
            with local.begin() as db:
                for action in (
                    "analysis:canvas:read",
                    "analysis:canvas:manage",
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

                author = login(tenant.initial_admin_username)
                set_tenant_model_tier_grants(client, author, {model_id: "summary"})
                peer = login(sample.accounts["王芳"].username)
                grants = [
                    {
                        "grantee_type": "employee",
                        "grantee_id": str(sample.accounts["王芳"].employee_ids_by_tenant["A"]),
                        "access_level": "read",
                    }
                ]
                dataset = client.post(
                    ANALYSIS + "/datasets",
                    headers=author,
                    json={"name": "保密数据集", "definition": {"kind": "departments"}, "grants": grants},
                ).json()["id"]
                root = {"type": "dataset", "id": "private_root", "config_version": 1, "config": {"dataset_id": dataset}}
                other_data = {"name": "保密维表", "definition": {"kind": "departments"}, "grants": grants}
                right_id = client.post(ANALYSIS + "/datasets", headers=author, json=other_data).json()["id"]
                right = {**root, "id": "other_root", "config": {"dataset_id": right_id}}
                join = {
                    "id": "both",
                    "type": "join",
                    "config_version": 1,
                    "config": {"left_key": "name", "right_key": "name", "how": "left"},
                }
                edges = [
                    {
                        "id": port,
                        "source": n["id"],
                        "target": "both",
                        "source_port": "output",
                        "target_port": port,
                        "ordinal": 0,
                    }
                    for n, port in ((root, "left"), (right, "right"))
                ]
                versions = {dataset: 1, right_id: 1}
                base: dict = {
                    "turn_id": str(uuid4()),
                    "dataset_id": dataset,
                    "workspace_id": str(uuid4()),
                    "revision": str(uuid4()),
                    "anchor": "both",
                    "anchor_port": "output",
                    "draft": {
                        "dataset_versions": versions,
                        "definition": {
                            "schema_version": 2,
                            "nodes": [root, right, join],
                            "edges": edges,
                        },
                    },
                }
                cid = client.post(CHAT, headers=author, json={}).json()["conversation_id"]
                other = client.post(CHAT, headers=peer, json={}).json()["conversation_id"]
                forged = client.post(
                    f"{CHAT}/{other}/chat", headers=peer, json={"question": "起草 Python", "proposal": base}
                )
                assert forged.status_code == 403, forged.text
                assert not requests
                path = f"{ANALYSIS}/proposals/{cid}"
                canvases = ANALYSIS + "/canvases"

                def propose(question: str) -> str:
                    base["turn_id"] = str(uuid4())
                    return client.post(
                        f"{CHAT}/{cid}/chat", headers=author, json={"question": question, "proposal": base}
                    ).text

                def inspect() -> dict:
                    response = client.post(path, headers=author, json={"base": base, "action": "inspect"})
                    assert response.status_code == 200, response.text
                    return response.json()["candidate"]

                assert "data-analysis-proposal" in propose("起草 SQL")
                with local.begin() as db:
                    db.exec_driver_sql("""
                    INSERT INTO analysis_runs(id,account_id,employee_id,active,cancel_requested,progress,expires_at)
                    SELECT gen_random_uuid(),account_id,employee_id,true,false,'{}',now()+interval '1 minute'
                    FROM analysis_proposals CROSS JOIN generate_series(1,2)""")
                with patch("app.modules.analysis.validation.run") as spawn:
                    busy = client.post(path, headers=author, json={"base": base, "action": "inspect"})
                    assert busy.json()["code"] == "ANALYSIS_USER_BUSY", busy.text
                    spawn.assert_not_called()
                with local.begin() as db:
                    db.exec_driver_sql("DELETE FROM analysis_runs WHERE active")
                with local.begin() as db:
                    db.exec_driver_sql("""
                    INSERT INTO analysis_runs(id,account_id,employee_id,active,cancel_requested,progress,expires_at)
                    SELECT gen_random_uuid(),gen_random_uuid(),gen_random_uuid(),true,false,'{}',
                           now()+interval '1 minute'
                    FROM generate_series(1,6)""")
                with patch("app.modules.analysis.validation.run") as spawn:
                    busy = client.post(path, headers=author, json={"base": base, "action": "inspect"})
                    assert busy.json()["code"] == "ANALYSIS_TENANT_BUSY", busy.text
                    spawn.assert_not_called()
                with local.begin() as db:
                    db.exec_driver_sql("DELETE FROM analysis_runs WHERE active")
                graph = inspect()
                sql = graph["nodes"][-1]
                assert sql["config"]["code_source"] == "ai_draft"
                assert "SELECT name" in sql["config"]["sql"]
                body: dict = {"name": "测试画布", "definition": graph}
                assert client.post(canvases, headers=author, json=body).status_code == 422
                preview = {
                    "dataset_versions": versions,
                    "definition": graph,
                    "node_id": "private_root",
                    "port": "output",
                }
                assert client.post(ANALYSIS + "/draft/preview", headers=author, json=preview).status_code == 403
                forged_sql = deepcopy(body)
                forged_sql["definition"]["nodes"][-1]["config"].pop("code_source")
                assert client.post(canvases, headers=author, json=forged_sql).status_code == 422
                validate = ANALYSIS + "/draft/validate"
                draft = {"dataset_versions": versions, "definition": forged_sql["definition"]}
                assert client.post(validate, headers=author, json=draft).json()["sql_pending"] == [sql["id"]]
                body["sql_confirmations"] = {sql["id"]: digest(sql["config"]["sql"])}
                sql_saved = client.post(canvases, headers=author, json=body)
                assert sql_saved.status_code == 200
                stored: dict = {
                    "dataset_versions": versions,
                    "definition": graph,
                    "canvas_id": sql_saved.json()["id"],
                    "version": 1,
                }
                assert client.post(validate, headers=author, json=stored).json()["sql_pending"] == []
                changed = deepcopy(stored)
                changed["definition"]["nodes"][-1]["config"] = {"sql": "SELECT count(*) FROM dataset"}
                assert client.post(validate, headers=author, json=changed).json()["sql_pending"] == [sql["id"]]

                # 推导时另一事务仍可改动提案。锁内必须重读摘要，拒绝已失效的推导结果。
                def concurrent_change(*_args: object, **_kwargs: object) -> object:
                    with local.begin() as db:
                        db.exec_driver_sql("SET LOCAL lock_timeout = '1s'")
                        assert (
                            db.exec_driver_sql(
                                "UPDATE analysis_proposals SET candidate_digest=repeat('a',64) WHERE state='ready'"
                            ).rowcount
                            == 1
                        )
                    return DEFAULT

                with patch.object(
                    proposal_service, "_validate", wraps=proposal_service._validate, side_effect=concurrent_change
                ) as check:
                    stale = client.post(path, headers=author, json={"base": base, "action": "inspect"})
                    check.assert_awaited_once()
                    assert stale.json()["state"] == "conflict", stale.text
                    assert stale.json()["candidate"] is None
                for invalid in [
                    "DELETE FROM dataset",
                    "SELECT count(*) FROM other",
                    "SELECT count(*) FROM dataset WHERE F1",
                ]:
                    code = invalid
                    assert "data-analysis-proposal" not in propose("起草 SQL")
                base["draft"]["definition"] = graph
                base["anchor"] = sql["id"]
                intent = "python_double"
                code = 'def compute(df): return df.with_columns((pl.col("F2") * 2).alias("result"))'
                response = propose("起草 Python")
                assert "data-analysis-proposal" in response, response
                graph = inspect()
                py = graph["nodes"][-1]
                assert "metric_0" in py["config"]["code"]
                assert py["config"]["code_source"] == "ai_draft"
                for marker in (
                    "private_root",
                    "other_root",
                    "保密维表",
                    right_id,
                    "保密数据集",
                    "metric_0",
                    "SELECT name",
                    dataset,
                    "起草 Python",
                ):
                    assert marker not in repr(requests)
                employees = client.post(
                    ANALYSIS + "/datasets",
                    headers=author,
                    json={"name": "员工保护", "definition": {"kind": "employees"}},
                ).json()["id"]
                private_root = {**root, "config": {"dataset_id": employees}}
                # D1 是非涉人部门表，助手必须按实际锚点拒绝 D2 明细公式。
                private_graph: dict = {"schema_version": 2, "nodes": [private_root, right], "edges": []}
                base["dataset_id"] = right_id
                base["draft"]["dataset_versions"] = {employees: 1, right_id: 1}
                base["draft"]["definition"] = private_graph
                base["anchor"] = root["id"]
                intent, code = "formula_double", "F1 * 2"
                before = len(requests)
                # 从涉人入口直接提问和打开现有公式助手都须在请求模型前失败。
                for anchor in (root["id"], "calc"):
                    if anchor == "calc":
                        private_graph["nodes"].append(
                            {
                                "type": "formula",
                                "id": "calc",
                                "config_version": 1,
                                "config": {"alias": "flag", "expression": "1"},
                            }
                        )
                        private_graph["edges"].append({**edges[0], "target": "calc", "target_port": "main"})
                        invalid_draft = client.post(validate, headers=author, json=base["draft"]).json()
                        assert invalid_draft["issues"][0]["code"] == "person_needs_aggregate"
                        assert invalid_draft["issues"][0]["node_id"] == "calc"
                    base["anchor"] = anchor
                    base["turn_id"] = str(uuid4())
                    blocked = client.post(
                        f"{CHAT}/{cid}/chat", headers=author, json={"question": "起草公式", "proposal": base}
                    )
                    assert blocked.status_code == 422, blocked.text
                    assert len(requests) == before
                private_graph["nodes"][2] = {
                    "type": "aggregate",
                    "id": "counts",
                    "config_version": 1,
                    "config": {
                        "groups": ["department_name"],
                        "measures": [{"op": "distinct_person", "alias": "people"}],
                    },
                }
                private_graph["edges"][0]["target"] = "counts"
                base["anchor"] = "counts"
                response = propose("起草公式")
                assert "data-analysis-proposal" in response, response
                assert inspect()["nodes"][-1]["config"]["expression"] == "people * 2"
                assert "department_name" not in repr(requests[before:])
                assert client.delete(f"{CHAT}/{cid}", headers=author).is_success
                body["definition"] = graph
                renamed = deepcopy(body)
                node = renamed["definition"]["nodes"][-1]
                node["config"]["code_source"] = "user"
                node["config"]["code"] += "\n"
                node["id"] = "renamed"
                renamed["definition"]["edges"][-1]["target"] = "renamed"
                assert client.post(canvases, headers=author, json=renamed).status_code == 422
                created = client.post(canvases, headers=author, json=body)
                assert created.status_code == 200, created.text
                resource = canvases + "/" + created.json()["id"]
                saved = client.get(resource, headers=author).json()
                assert saved["confirmations"] == {}
                assert saved["python_provenance"][py["id"]] == {
                    "version": 1,
                    "origin": "ai_draft",
                    "author_account_id": str(tenant.initial_admin_account_id),
                    "migrated": False,
                    "code_sha256": digest(py["config"]["code"]),
                }
                assert (
                    client.post(
                        resource + "/execute", headers=author, json={"version": 1, "node_id": "private_root"}
                    ).status_code
                    == 403
                )
                confirm = resource + "/python-nodes/" + py["id"] + "/confirm"
                assert (
                    client.post(
                        confirm, headers=author, json={"version": 1, "code_sha256": digest(py["config"]["code"])}
                    ).status_code
                    == 200
                )
                assert client.post(resource + "/execute", headers=author, json={"version": 2}).status_code == 200
                py["config"]["code"] += "\n"
                edited = client.post(canvases, headers=author, json={**body, "id": saved["id"], "version": 2})
                assert edited.status_code == 200, edited.text
                assert client.get(resource, headers=author).json()["confirmations"] == {}
                assert client.post(resource + "/execute", headers=author, json={"version": 3}).status_code == 403
                # 在已有 Python 的画布上新增手写分支，只给真正新增的手写节点签章。
                manual = deepcopy(py)
                manual["id"] = "manual"
                manual["config"]["code_source"] = "user"
                manual["config"]["code"] = py["config"]["code"].replace("* 2", "* 3")
                graph["nodes"].append(manual)
                graph["edges"].append({**graph["edges"][-1], "target": "manual", "id": "branch"})
                added = client.post(canvases, headers=author, json={**body, "id": saved["id"], "version": 3})
                assert added.status_code == 200, added.text
                stamps = client.get(resource, headers=author).json()["confirmations"]
                assert set(stamps) == {"manual"}
                assert stamps["manual"]["confirmed_code_sha256"] == digest(manual["config"]["code"])
                assert client.post(resource + "/execute", headers=author, json={"version": 4}).status_code == 403
                # 仅撤销右侧入口，不能靠选择仍有权限的左侧入口起草 SQL。
                revoked = client.post(
                    ANALYSIS + "/datasets",
                    headers=author,
                    json={**other_data, "id": right_id, "version": 1, "grants": []},
                )
                assert revoked.status_code == 200, revoked.text
                base.update(
                    dataset_id=dataset,
                    anchor="private_root",
                    turn_id=str(uuid4()),
                    draft={
                        "dataset_versions": {dataset: 1, right_id: 2},
                        "definition": {"schema_version": 2, "nodes": [root, right, join], "edges": edges},
                    },
                )
                before = len(requests)
                refused = client.post(
                    f"{CHAT}/{other}/chat", headers=peer, json={"question": "起草 SQL", "proposal": base}
                )
                assert refused.status_code == 403, refused.text
                assert len(requests) == before
        finally:
            local.dispose()
            asyncio.run(cleanup_golden_sample(sample))
