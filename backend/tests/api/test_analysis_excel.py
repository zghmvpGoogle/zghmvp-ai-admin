"""真实授权、隔离读取、端口祖先、运行号与跨账号边界。"""

import asyncio
import base64
import io
import secrets
from uuid import uuid4

from fastapi.testclient import TestClient
from httpx2 import Response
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


def workbook(department: str, last: str | None, name: str) -> str:
    book = Workbook()
    sheet = book.create_sheet("明细")
    sheet.append(["非表头"])
    sheet.append(["部门编号", "name", "未授权列"])
    for _ in range(9):
        sheet.append([department, name, "不可出现在预览中"])
    sheet.append([])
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
                manager = sample.accounts["王芳"]
                grants = [
                    {
                        "grantee_type": "employee",
                        "grantee_id": str(account.employee_ids_by_tenant["A"]),
                        "access_level": "read",
                    }
                    for account in (user, manager)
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
                assert columns.status_code == 200, columns.text
                assert columns.json()["suggested"] == {"name": 2}
                # 签定修订：结构探测阶段仅向本人 no-store 返回拼接表头与前 15 行预览网格，授权预览仍不含未授权列
                assert columns.json()["headers"] == ["部门编号", "name", "未授权列"]
                assert len(columns.json()["grid"]) > 0
                assert not columns.json()["rows"]
                body.update(department=1, mapping={"name": 2})
                assert client.post(inspect, headers=owner, json=body).status_code == 422
                body.update(department_mode="uuid")
                denied = client.post(
                    inspect, headers=limited, json={**body, "xlsx": workbook(good, forbidden, "临时甲")}
                )
                assert denied.status_code == 403, denied.text
                assert "临时甲" not in denied.text
                assert "第 13 行" in denied.text
                assert forbidden not in denied.text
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
                with db.begin() as c:
                    root_name = c.execute(text("SELECT name FROM departments WHERE parent_id IS NULL")).scalar_one()
                    c.execute(text("UPDATE departments SET name='销售一部' WHERE id=:id"), {"id": forbidden})

                def mapped(mode: str, first: str, last: str | None, headers: dict[str, str]) -> Response:
                    return client.post(
                        inspect,
                        headers=headers,
                        json={
                            **body,
                            "run_id": str(uuid4()),
                            "department_mode": mode,
                            "xlsx": workbook(first, last, "临时甲"),
                        },
                    )

                # 范围外同名部门既不制造歧义，也不被提示。授权范围同时包含两者时须消歧。
                exact = mapped("name", "销售一部", "销售一部", limited)
                assert exact.status_code == 200, exact.text
                assert "销售一部" not in exact.text
                assert good not in exact.text
                duplicate = mapped("name", "销售二部", "销售一部", owner)
                assert duplicate.status_code == 403, duplicate.text
                assert "第 13 行" in duplicate.text
                assert "重名" in duplicate.text
                assert "完整路径" in duplicate.text
                assert "销售一部" not in duplicate.text
                full = f"{root_name}/华东大区/销售一部"
                success = mapped("path", full, f"{root_name}/销售一部", owner)
                assert success.status_code == 200, success.text
                assert root_name not in success.text
                # 首尾空白会自动去除并匹配成功；内部多余空格、空值、越权和不存在部门仍返回一致的 403 提示
                assert mapped("name", "销售一部", " 销售一部 ", limited).status_code == 200
                errors = []
                for bad_value in (None, "销售 一部", "销售", "销售二部", "不存在"):
                    rejected = mapped("name", "销售一部", bad_value, limited)
                    assert rejected.status_code == 403, rejected.text
                    assert "第 13 行" in rejected.text
                    assert "临时甲" not in rejected.text
                    errors.append(rejected.json()["message"])
                assert len(set(errors)) == 1
                assert mapped("path", full, "华东大区/销售一部", owner).status_code == 403
                assert mapped("path", full, full, limited).status_code == 403
                # 预检后仅撤销末行部门的读取权限，其他部门和模板仍获授权。
                shared = client.put(path + "/grants", headers=owner, json={"version": 1, "grants": grants})
                assert shared.status_code == 200, shared.text
                east = login(manager.username)
                candidate = str(uuid4())
                verified = client.post(
                    inspect,
                    headers=east,
                    json={
                        **body,
                        "run_id": candidate,
                        "department_mode": "name",
                        "xlsx": workbook("销售一部", "销售二部", "临时甲"),
                    },
                )
                assert verified.status_code == 200, verified.text
                with db.begin() as c:
                    c.execute(
                        text(
                            "INSERT INTO employee_deny_rules(id,employee_id,department_id,rule_type,permission_code) "
                            "VALUES (:id,:employee,:department,'permission','org:department:read')"
                        ),
                        {
                            "id": uuid4(),
                            "employee": manager.employee_ids_by_tenant["A"],
                            "department": tenant.departments["sales_2"],
                        },
                    )
                    c.execute(text("UPDATE policy_version SET version=version+1"))
                revoked = client.post(
                    path + "/execute",
                    headers=east,
                    json={
                        "version": 2,
                        "run_id": candidate,
                        "node_id": "file",
                        "excel_inputs": {"file": verified.json()["ticket"]},
                    },
                )
                assert revoked.status_code == 403, revoked.text
                assert "第 13 行" in revoked.text
                assert "销售二部" not in revoked.text
                assert "临时甲" not in client.get(path, headers=owner).text
                with db.begin() as c:
                    assert "临时甲" not in str(c.execute(text("SELECT detail FROM tenant_audit_events")).all())
        finally:
            db.dispose()
            asyncio.run(cleanup_golden_sample(sample))
