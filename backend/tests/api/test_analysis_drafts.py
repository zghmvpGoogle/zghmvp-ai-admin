"""个人副本失权后可安全丢弃，不能锁死新建或遮住正式画布。"""

import asyncio
import secrets

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

from app.core.secret_box import generate_encryption_key
from app.main import create_app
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

                def root(name: str) -> dict[str, object]:
                    created = client.post(API + "/datasets", headers=admin, json={**dataset, "name": name})
                    assert created.status_code == 200, created.text
                    return {
                        "id": "root",
                        "type": "dataset",
                        "config_version": 1,
                        "config": {"dataset_id": created.json()["id"]},
                    }

                stable = root("正式数据集")
                changed = root("临时数据集")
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
                draft = {"definition": {**definition, "nodes": [changed, code]}, "dataset_version": 1}
                saved = []
                for base in ({}, {"canvas_id": canvas_id, "version": 1}):
                    if base and reason == "author_revoked":
                        draft = {"definition": {**definition, "nodes": [changed]}, "dataset_version": 1}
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

                identifier = result.json()["draft"]["definition"]["nodes"][0]["config"]["dataset_id"]
                if reason == "deleted":
                    assert (
                        client.delete(API + "/datasets/" + identifier, headers=admin, params={"version": 1}).status_code
                        == 200
                    )
                elif reason == "revoked":
                    revoked = {**dataset, "name": "临时数据集", "id": identifier, "version": 1, "grants": []}
                    assert client.post(API + "/datasets", headers=admin, json=revoked).status_code == 200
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
                fresh = client.put(DRAFT, headers=author, json={"definition": definition, "dataset_version": 1})
                if reason == "manage_revoked":
                    assert fresh.status_code == 403
                    return
                assert fresh.status_code == 200, fresh.text
                submit = {**formal, "name": "新画布", "draft_revision": fresh.json()["revision"]}
                assert client.post(API + "/canvases", headers=author, json=submit).status_code == 200
        finally:
            local.dispose()
            asyncio.run(cleanup_golden_sample(sample))
