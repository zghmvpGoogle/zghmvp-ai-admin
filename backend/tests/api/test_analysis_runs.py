"""真实租户事务覆盖准入、运行归属、取消与完成竞争和只追加审计。"""

import asyncio
import secrets
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

from app.core.secret_box import generate_encryption_key
from app.engine.analytics.graph import PlanGraph
from app.engine.analytics.isolated_plan import Progress, run
from app.engine.analytics.isolation import IsolationError, Job
from app.engine.analytics.sandbox import View
from app.main import create_app
from tests.api.test_data_sources import _auth, _login_tenant, _make_settings
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import build_golden_sample, cleanup_golden_sample

API = "/api/v1/tenant/analysis"


def test_run_control_and_audit(platform_admin_url: str) -> None:
    with temporary_platform_database(platform_admin_url) as (_, url):
        sample = asyncio.run(build_golden_sample(url))
        tenant = sample.tenants["A"]
        local = create_engine(make_url(url).set(database=tenant.database_name), poolclass=NullPool)
        try:
            with local.begin() as c:
                for permission in ("analysis:canvas:execute", "analysis:canvas:read"):
                    c.execute(
                        text("INSERT INTO role_permissions(role_id,permission_code) VALUES (:role,:perm)"),
                        {"role": tenant.roles["dept_manager"], "perm": permission},
                    )
            app = create_app(settings=_make_settings(url, secrets.token_hex(32), generate_encryption_key()))
            with TestClient(app, base_url="https://testserver") as client, ThreadPoolExecutor(1) as pool:

                def login(name: str) -> dict[str, str]:
                    return _auth(_login_tenant(client, username=name, tenant_id=tenant.tenant_id))

                owner = login(tenant.initial_admin_username)
                other = login(sample.accounts["王芳"].username)
                settings = client.put(
                    "/api/v1/tenant/settings",
                    headers=owner,
                    json={
                        "expected_version": 1,
                        "changes": [
                            {"key": "analysis.concurrent_per_" + key, "action": "set", "value": 1}
                            for key in ("user", "tenant")
                        ],
                    },
                )
                assert settings.status_code == 200, settings.text
                dataset = client.post(
                    API + "/datasets",
                    headers=owner,
                    json={"name": "内部部门", "definition": {"kind": "departments"}, "grants": []},
                ).json()["id"]
                definition = {
                    "schema_version": 2,
                    "nodes": [
                        {"id": "root", "type": "dataset", "config_version": 1, "config": {"dataset_id": dataset}},
                        {"id": "report", "type": "output", "config_version": 1, "config": {}},
                    ],
                    "edges": [
                        {
                            "id": "edge",
                            "source": "root",
                            "source_port": "output",
                            "target": "report",
                            "target_port": "main",
                            "ordinal": 0,
                        }
                    ],
                }
                created = client.post(
                    API + "/canvases", headers=owner, json={"name": "内部测试", "definition": definition}
                )
                assert created.status_code == 200, created.text
                execute = API + "/canvases/" + created.json()["id"] + "/execute"
                identifier = str(uuid4())
                status = API + "/runs/" + identifier
                request = {"run_id": identifier, "version": 1}
                ready, release = Event(), Event()

                def wait_for_cancel(
                    job: Job,
                    graph: PlanGraph,
                    views: dict[UUID, View],
                    scope: str,
                    port: str | None,
                    progress: Progress,
                ) -> object:
                    result = run(job, graph, views, scope, port, progress)
                    ready.set()
                    assert release.wait(15)
                    return result

                with patch("app.modules.analysis.service.run", side_effect=wait_for_cancel):
                    work = pool.submit(client.post, execute, headers=owner, json=request)
                    try:
                        assert ready.wait(15)
                        current = client.get(status, headers=owner).json()
                        assert current["state"] == "running"
                        assert {n["node_id"] for n in current["nodes"]} == {"root", "report"}
                        assert client.get(status, headers=other).status_code == 404
                        assert client.post(status + "/cancel", headers=other).status_code == 404
                        assert (
                            client.post(execute, headers=owner, json={"version": 1}).json()["code"]
                            == "ANALYSIS_USER_BUSY"
                        )
                        assert (
                            client.post(execute, headers=other, json={"version": 1}).json()["code"]
                            == "ANALYSIS_TENANT_BUSY"
                        )
                        assert client.post(status + "/cancel", headers=owner).status_code == 200
                    finally:
                        release.set()
                    response = work.result(timeout=10)
                assert response.json()["code"] == "ANALYSIS_CANCELLED", response.text
                final = client.get(status, headers=owner).json()
                assert final["state"] == "cancelled"
                assert client.post(status + "/cancel", headers=owner).json() == final
                assert client.post(execute, headers=owner, json=request).status_code == 409
                with local.begin() as c:
                    records = (
                        c.execute(
                            text("SELECT detail FROM tenant_audit_events WHERE detail->>'run_id'=:id"),
                            {"id": identifier},
                        )
                        .scalars()
                        .all()
                    )
                    assert sorted(r["node_id"] for r in records) == ["", "report", "root"]
                    assert next(r for r in records if not r["node_id"])["status"] == "cancelled"
                    for record in records:
                        assert set(record) == {
                            "node_id",
                            "node_type",
                            "run_id",
                            "status",
                            "duration_ms",
                            "error_code",
                            "row_count",
                            "suppressed",
                            "sha256",
                        }
                        assert record["row_count"] == 0
                        assert not record["sha256"]
                success = client.post(execute, headers=owner, json={"version": 1}).json()["status"]
                assert success["state"] == "succeeded"
                assert client.post(API + "/runs/" + success["run_id"] + "/cancel", headers=owner).json() == success
                for state in (current, final, success):
                    assert all(set(n) == {"node_id", "state", "duration_ms", "error_code"} for n in state["nodes"])
                    assert "内部" not in str(state)
                for error, code in ((IsolationError, "ANALYSIS_ISOLATION"), (TimeoutError, "ANALYSIS_TIMEOUT")):
                    with patch("app.modules.analysis.service.run", side_effect=error("绝不回传异常内容")):
                        failed = client.post(execute, headers=owner, json={"version": 1})
                    assert failed.json()["code"] == code
                    assert "绝不回传" not in failed.text
                    first, downstream = failed.json()["detail"]["status"]["nodes"]
                    assert first["state"] == "failed"
                    assert first["error_code"] == code
                    assert downstream["state"] == "skipped"
        finally:
            local.dispose()
            asyncio.run(cleanup_golden_sample(sample))
