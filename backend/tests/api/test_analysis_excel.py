"""真实授权、隔离读取、端口祖先、运行号与跨账号边界。"""

import asyncio
import base64
import io
import secrets
from uuid import uuid4

from fastapi.testclient import TestClient
from openpyxl import Workbook
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

from app.core.secret_box import generate_encryption_key
from app.main import create_app
from tests.api.test_data_sources import _auth, _login_tenant, _make_settings
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import build_golden_sample, cleanup_golden_sample

API = "/api/v1/tenant/analysis"


def workbook(department: str, last: str, name: str) -> str:
    book = Workbook()
    sheet = book.create_sheet("明细")
    sheet.append(["非表头"])
    sheet.append(["部门编号", "name", "未授权列"])
    for _ in range(9):
        sheet.append([department, name, "不可出现在预览中"])
    sheet.append([last, name, "不可出现在预览中"])
    output = io.BytesIO()
    book.save(output)
    return base64.b64encode(output.getvalue()).decode()


def test_excel_run(platform_admin_url: str) -> None:
    with temporary_platform_database(platform_admin_url) as (_, url):
        sample = asyncio.run(build_golden_sample(url))
        tenant = sample.tenants["A"]
        db = create_engine(make_url(url).set(database=tenant.database_name), poolclass=NullPool)
        try:
            with db.begin() as c:
                for permission in (
                    "analysis:dataset:read",
                    "analysis:canvas:read",
                    "analysis:canvas:execute",
                    "org:department:read",
                ):
                    c.execute(
                        text("INSERT INTO role_permissions(role_id,permission_code) VALUES (:role,:perm)"),
                        {"role": tenant.roles["dept_manager"], "perm": permission},
                    )
            app = create_app(settings=_make_settings(url, secrets.token_hex(32), generate_encryption_key()))
            with TestClient(app, base_url="https://testserver") as client:

                def login(name: str) -> dict[str, str]:
                    return _auth(_login_tenant(client, username=name, tenant_id=tenant.tenant_id))

                owner = login(tenant.initial_admin_username)
                user = sample.accounts["李华"]
                limited = login(user.username)
                grants = [
                    {
                        "grantee_type": "employee",
                        "grantee_id": str(user.employee_ids_by_tenant["A"]),
                        "access_level": "read",
                    }
                ]
                dataset = client.post(
                    API + "/datasets",
                    headers=owner,
                    json={"name": "模板", "definition": {"kind": "departments"}, "grants": grants},
                ).json()["id"]
                employee = client.post(
                    API + "/datasets",
                    headers=owner,
                    json={"name": "人员", "definition": {"kind": "employees"}, "grants": []},
                ).json()["id"]
                root = {"id": "file", "type": "excel", "config_version": 1, "config": {"dataset_id": dataset}}
                graph = {
                    "schema_version": 2,
                    "nodes": [root, {**root, "id": "other"}, {**root, "id": "actual", "type": "dataset"}],
                    "edges": [],
                }
                saved = client.post(API + "/canvases", headers=owner, json={"name": "部门数据", "definition": graph})
                assert saved.status_code == 200, saved.text
                path = API + "/canvases/" + saved.json()["id"]
                assert client.post(path + "/schema", headers=owner, json={"version": 1}).status_code == 200
                assert (
                    client.post(path + "/execute", headers=owner, json={"version": 1, "node_id": "actual"}).status_code
                    == 200
                )
                assert client.post(path + "/execute", headers=owner, json={"version": 1}).status_code == 422
                draft = {"definition": graph, "dataset_versions": {dataset: 1}}
                bad = {
                    **draft,
                    "definition": {**graph, "nodes": [{**root, "config": {"dataset_id": dataset, "xlsx": "私密"}}]},
                }
                assert client.put(API + "/draft", headers=owner, json=bad).status_code == 422
                good = str(tenant.departments["sales_1"])
                forbidden = str(tenant.departments["finance"])
                inspect = API + "/excel/inspect"
                run_id = str(uuid4())
                body = {
                    "run_id": run_id,
                    "node_id": "file",
                    "dataset_id": dataset,
                    "version": 1,
                    "xlsx": workbook(good, good, "临时甲"),
                }
                sheets = client.post(inspect, headers=owner, json=body)
                assert sheets.status_code == 200, sheets.text
                assert sheets.json()["sheets"] == ["Sheet", "明细"]
                assert sheets.headers["cache-control"] == "no-store"
                assert client.post(inspect, headers=owner, json={**body, "dataset_id": employee}).status_code == 403
                body.update(sheet="明细", header=2)
                columns = client.post(inspect, headers=owner, json=body)
                assert columns.json()["suggested"] == {"name": 2}
                assert "未授权列" not in columns.text
                assert not columns.json()["rows"]
                body.update(department=1, mapping={"name": 2})
                denied = client.post(
                    inspect, headers=limited, json={**body, "xlsx": workbook(good, forbidden, "临时甲")}
                )
                assert denied.status_code == 403, denied.text
                assert "临时甲" not in denied.text
                assert client.post(inspect, headers=limited, json=body).status_code == 200
                invalid = client.post(inspect, headers=owner, json={**body, "xlsx": workbook(good, good, "=1+2")})
                assert invalid.status_code == 422
                assert "1+2" not in invalid.text
                assert client.post(inspect, headers=owner, json={**body, "mapping": {"salary": 2}}).status_code == 422
                assert client.post(inspect, headers=owner, json={**body, "mapping": {"name": 1}}).status_code == 422
                response = client.post(inspect, headers=owner, json=body)
                assert response.status_code == 200, response.text
                assert response.json()["rows"] == [{"name": "临时甲"}] * 8
                assert response.json()["count"] == 10
                assert good not in response.text
                assert "不可出现在预览中" not in response.text
                ticket = response.json()["ticket"]
                run = {"version": 1, "run_id": run_id, "excel_inputs": {"file": ticket}, "node_id": "file"}
                assert (
                    client.post(path + "/execute", headers=owner, json={**run, "run_id": str(uuid4())}).status_code
                    == 422
                )
                result = client.post(path + "/execute", headers=owner, json=run)
                assert result.status_code == 200, result.text
                assert result.json()["nodes"][0]["rows"] == [{"name": "临时甲"}] * 10
                assert not result.json()["nodes"][0]["evidence"]
                assert client.post(path + "/execute", headers=owner, json=run).status_code == 409
                new = str(uuid4())
                inputs = {}
                for key, name in (("file", "临时乙"), ("other", "临时丙")):
                    data = {**body, "run_id": new, "node_id": key, "xlsx": workbook(good, good, name)}
                    inputs[key] = client.post(inspect, headers=owner, json=data).json()["ticket"]
                rerun = client.post(
                    path + "/execute", headers=owner, json={"version": 1, "run_id": new, "excel_inputs": inputs}
                )
                assert rerun.status_code == 200, rerun.text
                assert [v["rows"][0]["name"] for v in rerun.json()["nodes"][:2]] == ["临时乙", "临时丙"]
                for headers, expected in ((limited, 422), (owner, 200)):
                    candidate = str(uuid4())
                    token = client.post(inspect, headers=headers, json={**body, "run_id": candidate}).json()["ticket"]
                    preview = client.post(
                        API + "/draft/preview",
                        headers=owner,
                        json={
                            **draft,
                            "run_id": candidate,
                            "port": "output",
                            "node_id": "file",
                            "excel_inputs": {"file": token},
                        },
                    )
                    assert preview.status_code == expected, preview.text
                assert "临时甲" not in client.get(path, headers=owner).text
                with db.begin() as c:
                    assert "临时甲" not in str(c.execute(text("SELECT detail FROM tenant_audit_events")).all())
        finally:
            db.dispose()
            asyncio.run(cleanup_golden_sample(sample))
