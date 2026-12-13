"""个人副本失权后可安全丢弃，不能锁死新建或遮住正式画布。"""

import asyncio
import secrets
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

from app.core.secret_box import generate_encryption_key
from app.main import create_app
from app.modules.analysis import validation
from tests.api.test_data_sources import _auth, _login_tenant, _make_settings
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import build_golden_sample, cleanup_golden_sample

API = "/api/v1/tenant/analysis"
DRAFT = API + "/draft"


@pytest.mark.parametrize("reason", ["deleted", "revoked", "author_revoked", "manage_revoked"])
def test_discard_unavailable_draft(platform_admin_url: str, reason: str) -> None:
    with temporary_platform_database(platform_admin_url) as (_, url):
        sample = asyncio.run(build_golden_sample(url))
        tenant = sample.tenants["A"]
        local = create_engine(make_url(url).set(database=tenant.database_name), poolclass=NullPool)
        try:
            role = tenant.roles["dept_manager"]
            with local.begin() as c:
                for perm in (
                    "analysis:dataset:read",
                    "analysis:canvas:read",
                    "analysis:canvas:manage",
                    "analysis:canvas:execute",
                    "analysis:python:author",
                    "org:department:read",
                ):
                    c.execute(
                        text("INSERT INTO role_permissions(role_id,permission_code) VALUES (:role,:perm)"),
                        {"role": role, "perm": perm},
                    )
            app = create_app(settings=_make_settings(url, secrets.token_hex(32), generate_encryption_key()))
            with TestClient(app, base_url="https://testserver") as client:

                def login(username: str) -> dict[str, str]:
                    return _auth(_login_tenant(client, username=username, tenant_id=tenant.tenant_id))

                admin = login(tenant.initial_admin_username)
                account = sample.accounts["王芳"]
                author = login(account.username)
                grant = {
                    "grantee_type": "employee",
                    "grantee_id": str(account.employee_ids_by_tenant["A"]),
                    "access_level": "read",
                }
                dataset = {"definition": {"kind": "departments"}, "grants": [grant]}

                def root(name: str, node_id: str) -> tuple[str, dict[str, object]]:
                    created = client.post(API + "/datasets", headers=admin, json={**dataset, "name": name})
                    assert created.status_code == 200, created.text
                    return created.json()["id"], {
                        "id": node_id,
                        "type": "dataset",
                        "config_version": 1,
                        "config": {"dataset_id": created.json()["id"]},
                    }

                first, stable = root("正式数据集", "root")
                identifier, changed = root("临时数据集", "other")
                definition = {"schema_version": 2, "edges": [], "nodes": [stable]}
                formal = {"name": "原画布", "definition": definition}
                initial = formal
                if reason == "author_revoked":
                    # 个人副本已删掉代码，但正式版本仍需要作者权限。
                    python = {
                        "id": "calc",
                        "type": "python",
                        "config_version": 1,
                        "config": {"code": "def compute(df): return 1", "code_source": "user"},
                    }
                    edge = {
                        "id": "edge",
                        "source": "root",
                        "target": "calc",
                        "source_port": "output",
                        "target_port": "main",
                        "ordinal": 0,
                    }
                    initial = {**formal, "definition": {**definition, "nodes": [stable, python], "edges": [edge]}}
                canvas = client.post(API + "/canvases", headers=author, json=initial)
                assert canvas.status_code == 200, canvas.text
                canvas_id = canvas.json()["id"]
                code = {"id": "py", "type": "python", "config_version": 1, "config": {"code": "个人未完成代码"}}
                combined = {
                    "id": "merged",
                    "type": "join",
                    "config_version": 1,
                    "config": {"left_key": "name", "right_key": "name", "how": "inner"},
                }
                edges = [
                    {
                        "id": port,
                        "source": source,
                        "source_port": "output",
                        "target": "merged",
                        "target_port": port,
                        "ordinal": 0,
                    }
                    for source, port in [("other", "right"), ("root", "left")]
                ]
                pair = {**definition, "nodes": [stable, changed, combined], "edges": edges}
                versions = {first: 1, identifier: 1}
                candidate = {"definition": pair, "dataset_versions": versions}
                preview = {**candidate, "node_id": "merged", "port": "output"}
                if reason == "revoked":
                    checked = client.post(DRAFT + "/validate", headers=author, json=candidate)
                    assert checked.status_code == 200, checked.text
                    assert not checked.json()["issues"]
                    assert all(n["schema_only"] and not n["rows"] for n in checked.json()["nodes"])
                    result = client.post(DRAFT + "/preview", headers=author, json=preview)
                    assert result.status_code == 200, result.text
                    assert result.json()["candidate"]
                    left, right, node = result.json()["nodes"]
                    assert {left["node_id"], right["node_id"]} == {"root", "other"}
                    assert (node["node_id"], node["port"], node["columns"]) == ("merged", "output", {"name": "String"})
                    assert node["rows"]
                    assert all(set(row) == {"name"} for row in node["rows"])
                    with patch.object(validation, "_load", wraps=validation._load) as load:
                        single = client.post(DRAFT + "/preview", headers=author, json={**preview, "node_id": "root"})
                        assert single.status_code == 200, single.text
                        assert [
                            str(call.args[2]) for call in load.await_args_list if not call.kwargs["structure_only"]
                        ] == [first]
                    for invalid in ({first: 1}, {**versions, identifier: 2}):
                        denied = client.post(
                            DRAFT + "/preview", headers=author, json={**preview, "dataset_versions": invalid}
                        )
                        assert denied.status_code == (422 if len(invalid) == 1 else 409)
                draft = {**candidate, "definition": {**pair, "nodes": [stable, changed, combined, code]}}
                saved = []
                for base in ({}, {"canvas_id": canvas_id, "version": 1}):
                    if base and reason == "author_revoked":
                        draft = candidate
                    result = client.put(DRAFT, headers=author, json={**draft, **base})
                    assert result.status_code == 200, result.text
                    params = {"canvas_id": canvas_id} if base else {}
                    assert client.get(DRAFT, headers=author, params=params).json()["draft"] == result.json()["draft"]
                    for _ in range(3):
                        result = client.put(
                            DRAFT, headers=author, json={**draft, **base, "revision": result.json()["revision"]}
                        )
                        assert result.status_code == 200
                    saved.append((params, result.json()["revision"]))

                if reason == "deleted":
                    assert (
                        client.delete(API + "/datasets/" + identifier, headers=admin, params={"version": 1}).status_code
                        == 200
                    )
                elif reason == "revoked":
                    renamed = {**dataset, "name": "第二入口", "id": identifier, "version": 1}
                    assert client.post(API + "/datasets", headers=admin, json=renamed).status_code == 200
                    assert client.get(DRAFT, headers=author).json()["conflict"]
                    assert client.post(DRAFT + "/preview", headers=author, json=preview).status_code == 409
                    updated = {**preview, "dataset_versions": {first: 1, identifier: 2}}
                    assert client.post(DRAFT + "/preview", headers=author, json=updated).status_code == 200
                    revoked = {**renamed, "version": 2, "grants": []}
                    assert client.post(API + "/datasets", headers=admin, json=revoked).status_code == 200
                    assert (
                        client.post(DRAFT + "/preview", headers=author, json={**preview, "node_id": "root"}).status_code
                        == 403
                    )
                    assert client.post(DRAFT + "/validate", headers=author, json=candidate).status_code == 403
                else:
                    with local.begin() as c:
                        c.execute(
                            text("DELETE FROM role_permissions WHERE role_id=:role AND permission_code=:code"),
                            {
                                "role": role,
                                "code": "analysis:canvas:manage"
                                if reason == "manage_revoked"
                                else "analysis:python:author",
                            },
                        )
                        c.execute(text("UPDATE policy_version SET version=version+1"))

                assert client.get(API + "/canvases/" + canvas_id, headers=author).status_code == 200
                for params, revision in saved:
                    result = client.get(DRAFT, headers=author, params=params)
                    assert result.status_code == 200, result.text
                    assert result.json() == {
                        "draft": None,
                        "revision": revision,
                        "conflict": False,
                        "unavailable": True,
                    }
                    discard = {**params, "revision": revision}
                    assert (
                        client.delete(DRAFT, headers=admin, params=discard).json()["code"] == "OBJECT_VERSION_CONFLICT"
                    )
                    assert client.delete(DRAFT, headers=author, params=discard).status_code == 200
                    assert client.get(DRAFT, headers=author, params=params).json() == {
                        "draft": None,
                        "revision": None,
                        "conflict": False,
                        "unavailable": False,
                    }
                with local.begin() as c:
                    events = c.execute(
                        text(
                            "SELECT action, detail, target_id FROM tenant_audit_events "
                            "WHERE action IN ('analysis_draft.write','analysis_draft.discard')"
                        )
                    ).all()
                    assert len(events) == 4
                    assert {(action, target) for action, _, target in events} == {
                        (action, target)
                        for action in ("analysis_draft.write", "analysis_draft.discard")
                        for target in (None, canvas_id)
                    }
                    assert all(not detail for _, detail, _ in events)
                fresh = client.put(
                    DRAFT, headers=author, json={"definition": definition, "dataset_versions": {first: 1}}
                )
                if reason == "manage_revoked":
                    assert fresh.status_code == 403
                    return
                assert fresh.status_code == 200, fresh.text
                submit = {**formal, "name": "新画布", "draft_revision": fresh.json()["revision"]}
                assert client.post(API + "/canvases", headers=author, json=submit).status_code == 200
        finally:
            local.dispose()
            asyncio.run(cleanup_golden_sample(sample))
