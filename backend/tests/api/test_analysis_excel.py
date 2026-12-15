"""纯自由本地表格输入（无模板、无部门列、中文字段、CSV/多行表头）、本地域隔离与跨账号边界。"""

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


def workbook(region: str, amount: object) -> str:
    book = Workbook()
    sheet = book.create_sheet("明细")
    sheet.append(["2026年台账说明"])
    sheet.append(["区域", "销售额", "未选列"])
    for _ in range(10):
        sheet.append([region, amount, "不可出现在执行结果中"])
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
                    "analysis:canvas:read",
                    "analysis:canvas:execute",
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
                dataset = client.post(
                    API + "/datasets",
                    headers=owner,
                    json={"name": "部门库表", "definition": {"kind": "departments"}, "grants": []},
                ).json()["id"]
                employee = client.post(
                    API + "/datasets",
                    headers=owner,
                    json={"name": "人员", "definition": {"kind": "employees"}, "grants": []},
                ).json()["id"]

                # 1. 纯自由本地表格画布（不绑定任何数据库数据集、无需部门列，原生中文字段全链路可用）
                excel_cols = {"区域": "dimension", "销售额": "measure"}
                root = {"id": "file", "type": "excel", "config_version": 1, "config": {"columns": excel_cols}}
                graph = {
                    "schema_version": 2,
                    "nodes": [
                        root,
                        {
                            "id": "agg",
                            "type": "aggregate",
                            "config_version": 1,
                            "config": {
                                "groups": ["区域"],
                                "measures": [{"op": "sum", "column": "销售额", "alias": "总销售额"}],
                            },
                        },
                        {
                            "id": "sql_node",
                            "type": "sql",
                            "config_version": 1,
                            "config": {
                                "code_source": "user",
                                "sql": 'SELECT "区域", sum("销售额") FROM dataset GROUP BY "区域"',
                            },
                        },
                    ],
                    "edges": [
                        {
                            "id": "e1",
                            "source": "file",
                            "source_port": "output",
                            "target": "agg",
                            "target_port": "main",
                            "ordinal": 0,
                        },
                        {
                            "id": "e2",
                            "source": "file",
                            "source_port": "output",
                            "target": "sql_node",
                            "target_port": "main",
                            "ordinal": 0,
                        },
                    ],
                }
                saved = client.post(
                    API + "/canvases", headers=owner, json={"name": "纯自由表格分析", "definition": graph}
                )
                assert saved.status_code == 200, saved.text
                path = API + "/canvases/" + saved.json()["id"]
                assert client.post(path + "/schema", headers=owner, json={"version": 1}).status_code == 200
                # 未附带文件运行必须 422
                assert client.post(path + "/execute", headers=owner, json={"version": 1}).status_code == 422

                # 2. 草稿禁止夹带文件原文或其他未允许字段
                draft = {
                    "canvas_id": saved.json()["id"],
                    "version": 1,
                    "definition": graph,
                    "dataset_versions": {},
                }
                bad = {
                    **draft,
                    "definition": {**graph, "nodes": [{**root, "config": {"columns": excel_cols, "xlsx": "私密"}}]},
                }
                assert client.put(API + "/draft", headers=owner, json=bad).status_code == 422

                # 3. 仅有画布读写/执行权（无数据集读权、无部门读权）即可完成自由表格预检
                inspect = API + "/excel/inspect"
                run_id = str(uuid4())
                body: dict[str, object] = {"run_id": run_id, "node_id": "file", "xlsx": workbook("华东", "¥1,000")}
                sheets = client.post(inspect, headers=limited, json=body)
                assert sheets.status_code == 200, sheets.text
                assert sheets.json()["sheets"] == ["Sheet", "明细"]
                assert sheets.headers["cache-control"] == "no-store"

                # 4. 结构探测返回前 15 行网格及自动推断的原生中文字段名与维度/度量
                body.update(sheet="明细", header=2)
                probe = client.post(inspect, headers=owner, json=body)
                assert probe.status_code == 200, probe.text
                assert [(c["name"], c["kind"]) for c in probe.json()["suggested_columns"]] == [
                    ("区域", "dimension"),
                    ("销售额", "measure"),
                    ("未选列", "dimension"),
                ]
                assert len(probe.json()["grid"]) > 0
                assert not probe.json()["rows"]

                # 5. 无缓存值公式必须报 422
                invalid_formula = client.post(inspect, headers=owner, json={**body, "xlsx": workbook("华东", "=1+2")})
                assert invalid_formula.status_code == 422
                assert "1+2" not in invalid_formula.text

                # 6. 提交所选保留列（去掉未选列），签发短期凭据并执行画布（含中文汇总与中文 SQL）
                selected = [
                    {"index": 1, "name": "区域", "kind": "dimension"},
                    {"index": 2, "name": "销售额", "kind": "measure"},
                ]
                body["selected_columns"] = selected
                checked = client.post(inspect, headers=owner, json=body)
                assert checked.status_code == 200, checked.text
                assert checked.json()["count"] == 10
                assert checked.json()["rows"] == [{"区域": "华东", "销售额": 1000.0}] * 8
                assert "不可出现在执行结果中" not in checked.text
                ticket = checked.json()["ticket"]

                # 绑定 run_id 校验 + 执行成功 + 同 run_id 重放 409
                run = {"version": 1, "run_id": run_id, "excel_inputs": {"file": ticket}}
                assert (
                    client.post(path + "/execute", headers=owner, json={**run, "run_id": str(uuid4())}).status_code
                    == 422
                )
                result = client.post(path + "/execute", headers=owner, json=run)
                assert result.status_code == 200, result.text
                nodes_by_id = {n["node_id"]: n for n in result.json()["nodes"]}
                assert nodes_by_id["agg"]["rows"] == [{"区域": "华东", "总销售额": 10000.0}]
                assert list(nodes_by_id["sql_node"]["rows"][0].values()) == ["华东", 10000.0]
                assert not nodes_by_id["file"]["evidence"]
                assert client.post(path + "/execute", headers=owner, json=run).status_code == 409

                # 7. 跨账号使用他人凭据必须拒绝（422），本人草稿预览正常通过
                for headers, expected in ((limited, 422), (owner, 200)):
                    candidate = str(uuid4())
                    token = client.post(inspect, headers=headers, json={**body, "run_id": candidate}).json()["ticket"]
                    preview_resp = client.post(
                        API + "/draft/preview",
                        headers=owner,
                        json={
                            **draft,
                            "run_id": candidate,
                            "port": "output",
                            "node_id": "agg",
                            "excel_inputs": {"file": token},
                        },
                    )
                    assert preview_resp.status_code == expected, preview_resp.text

                # 8. 支持直接上传 CSV（含 GB18030 中文）执行
                csv_run = str(uuid4())
                csv_b64 = base64.b64encode("区域,销售额\n华南,250\n华南,750\n".encode("gb18030")).decode()
                csv_ticket = client.post(
                    inspect,
                    headers=owner,
                    json={
                        "run_id": csv_run,
                        "node_id": "file",
                        "xlsx": csv_b64,
                        "sheet": "CSV",
                        "header": 1,
                        "selected_columns": selected,
                    },
                ).json()["ticket"]
                csv_exec = client.post(
                    path + "/execute",
                    headers=owner,
                    json={"version": 1, "run_id": csv_run, "excel_inputs": {"file": csv_ticket}},
                )
                assert csv_exec.status_code == 200, csv_exec.text
                assert {n["node_id"]: n["rows"] for n in csv_exec.json()["nodes"]}["agg"] == [
                    {"区域": "华南", "总销售额": 1000.0}
                ]

                # 9. 本地域安全隔离：禁止本地表格与数据库部门表 join，禁止涉人表 lookup 本地表格
                for bad_graph in (
                    {
                        "schema_version": 2,
                        "nodes": [
                            root,
                            {"id": "db", "type": "dataset", "config_version": 1, "config": {"dataset_id": dataset}},
                            {
                                "id": "j",
                                "type": "join",
                                "config_version": 1,
                                "config": {"left_key": "区域", "right_key": "name", "how": "inner"},
                            },
                        ],
                        "edges": [
                            {
                                "id": "e1",
                                "source": "file",
                                "source_port": "output",
                                "target": "j",
                                "target_port": "left",
                                "ordinal": 0,
                            },
                            {
                                "id": "e2",
                                "source": "db",
                                "source_port": "output",
                                "target": "j",
                                "target_port": "right",
                                "ordinal": 0,
                            },
                        ],
                    },
                    {
                        "schema_version": 2,
                        "nodes": [
                            {"id": "emp", "type": "dataset", "config_version": 1, "config": {"dataset_id": employee}},
                            root,
                            {
                                "id": "lk",
                                "type": "lookup",
                                "config_version": 1,
                                "config": {"left_key": "department_name", "right_key": "区域"},
                            },
                        ],
                        "edges": [
                            {
                                "id": "e1",
                                "source": "emp",
                                "source_port": "output",
                                "target": "lk",
                                "target_port": "left",
                                "ordinal": 0,
                            },
                            {
                                "id": "e2",
                                "source": "file",
                                "source_port": "output",
                                "target": "lk",
                                "target_port": "right",
                                "ordinal": 0,
                            },
                        ],
                    },
                ):
                    rejected = client.post(
                        API + "/canvases", headers=owner, json={"name": "非法混连", "definition": bad_graph}
                    )
                    assert rejected.status_code == 422

                # 10. 确认原始行数据既不进入画布定义也不进入租户审计日志
                assert "华东" not in client.get(path, headers=owner).text
                with db.begin() as c:
                    assert "华东" not in str(c.execute(text("SELECT detail FROM tenant_audit_events")).all())
        finally:
            db.dispose()
            asyncio.run(cleanup_golden_sample(sample))
