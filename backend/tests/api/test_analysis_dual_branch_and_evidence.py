"""双分支均价金标准（20.0 vs 22.5）、公式/SQL/Python/图表核查依据与安全边界全链路 API 回归测试（P1-07 / #314）。"""

import asyncio
import base64
import json
import secrets
from uuid import uuid4

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

from app.auth.permissions import (
    ANALYSIS_CANVAS_EXECUTE,
    ANALYSIS_CANVAS_MANAGE,
    ANALYSIS_CANVAS_READ,
    ANALYSIS_DATASET_MANAGE,
    ANALYSIS_DATASET_READ,
    ANALYSIS_PYTHON_AUTHOR,
    DATA_SOURCE_MANAGE,
    ORG_DEPARTMENT_READ,
    USER_EMPLOYEE_READ,
)
from app.core.secret_box import generate_encryption_key
from app.db.tenant.employees import Employee
from app.engine.analytics.plan import digest
from app.main import create_app
from app.modules.analysis.schemas import RUN_STREAM_MEDIA_TYPE
from tests.api.test_analysis_chat import ANALYSIS
from tests.api.test_analysis_projects_and_policies_api import _grant_tenant_role
from tests.api.test_data_sources import _auth, _login_tenant, _make_settings, _temporary_external_pg_db
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import build_golden_sample, cleanup_golden_sample


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def _build_dual_branch_plan(
    dataset_id: str,
    *,
    collect_col: str,
    store_col: str,
    price_col: str,
    include_python: bool = True,
    python_source: str = "ai_draft",
) -> dict[str, object]:
    sql_rec = f'SELECT avg("{price_col}") FROM dataset'
    sql_eq = 'SELECT avg("store_avg") FROM dataset'
    py_code = f'def compute(df):\n    return df.with_columns((pl.col("{price_col}") * 1.13).alias("py_taxed"))'
    nodes: list[dict[str, object]] = [
        {"id": "src", "type": "dataset", "config_version": 1, "config": {"dataset_id": dataset_id}},
        {
            "id": "dedup",
            "type": "deduplicate",
            "config_version": 1,
            "config": {"keys": [collect_col], "order_by": price_col, "descending": False},
        },
        {
            "id": "rec_agg",
            "type": "aggregate",
            "config_version": 1,
            "config": {
                "groups": [],
                "measures": [
                    {"op": "count", "column": None, "alias": "cnt"},
                    {"op": "sum", "column": price_col, "alias": "total_price"},
                    {"op": "avg", "column": price_col, "alias": "record_avg"},
                ],
            },
        },
        {
            "id": "by_store",
            "type": "aggregate",
            "config_version": 1,
            "config": {
                "groups": [store_col],
                "measures": [{"op": "avg", "column": price_col, "alias": "store_avg"}],
            },
        },
        {
            "id": "eq_agg",
            "type": "aggregate",
            "config_version": 1,
            "config": {
                "groups": [],
                "measures": [{"op": "avg", "column": "store_avg", "alias": "equal_weight_avg"}],
            },
        },
        {
            "id": "tax_formula",
            "type": "formula",
            "config_version": 1,
            "config": {"alias": "taxed_price", "expression": f"{price_col} * 1.13"},
        },
        {
            "id": "diff_formula",
            "type": "formula",
            "config_version": 1,
            "config": {"alias": "price_diff", "expression": "store_avg - 20"},
        },
        {
            "id": "store_chart",
            "type": "chart",
            "config_version": 1,
            "config": {"chart_type": "bar", "axis": store_col, "measures": ["store_avg", "price_diff"]},
        },
        {"id": "sql_rec", "type": "sql", "config_version": 1, "config": {"sql": sql_rec, "code_source": "user"}},
        {"id": "sql_eq", "type": "sql", "config_version": 1, "config": {"sql": sql_eq, "code_source": "user"}},
    ]
    edges: list[dict[str, object]] = [
        {"id": "e1", "source": "src", "source_port": "output", "target": "dedup", "target_port": "main", "ordinal": 0},
        {
            "id": "e2",
            "source": "dedup",
            "source_port": "output",
            "target": "rec_agg",
            "target_port": "main",
            "ordinal": 0,
        },
        {
            "id": "e3",
            "source": "dedup",
            "source_port": "output",
            "target": "by_store",
            "target_port": "main",
            "ordinal": 0,
        },
        {
            "id": "e4",
            "source": "by_store",
            "source_port": "output",
            "target": "eq_agg",
            "target_port": "main",
            "ordinal": 0,
        },
        {
            "id": "e5",
            "source": "dedup",
            "source_port": "output",
            "target": "tax_formula",
            "target_port": "main",
            "ordinal": 0,
        },
        {
            "id": "e6",
            "source": "by_store",
            "source_port": "output",
            "target": "diff_formula",
            "target_port": "main",
            "ordinal": 0,
        },
        {
            "id": "e7",
            "source": "diff_formula",
            "source_port": "output",
            "target": "store_chart",
            "target_port": "main",
            "ordinal": 0,
        },
        {
            "id": "e8",
            "source": "dedup",
            "source_port": "output",
            "target": "sql_rec",
            "target_port": "main",
            "ordinal": 0,
        },
        {
            "id": "e9",
            "source": "by_store",
            "source_port": "output",
            "target": "sql_eq",
            "target_port": "main",
            "ordinal": 0,
        },
    ]
    if include_python:
        nodes.append(
            {
                "id": "py_tax",
                "type": "python",
                "config_version": 1,
                "config": {"code": py_code, "code_source": python_source, "groups": []},
            }
        )
        edges.append(
            {
                "id": "e10",
                "source": "dedup",
                "source_port": "output",
                "target": "py_tax",
                "target_port": "main",
                "ordinal": 0,
            }
        )
    return {"schema_version": 2, "nodes": nodes, "edges": edges}


def test_persistent_file_dual_branch_golden_evidence_preview_and_column_order_invariance(
    platform_admin_url: str,
) -> None:
    """持久文件两批（含列顺序颠倒）完整双分支画布 + 公式/SQL/Python签章/图表 + 全量/预览/流式核查依据。"""
    with temporary_platform_database(platform_admin_url) as (_, url):
        sample = asyncio.run(build_golden_sample(url))
        tenant_a = sample.tenants["A"]
        tenant_a_db_url = make_url(url).set(database=tenant_a.database_name).render_as_string(hide_password=False)
        settings = _make_settings(url, secrets.token_hex(32), generate_encryption_key())

        analyst_acc = sample.accounts["赵磊"]
        analyst_emp_id = analyst_acc.employee_ids_by_tenant["A"]
        # 故意不授予 org:department:read / user:employee:read，验证无部门市场文件分析不误触发组织权限
        _grant_tenant_role(
            tenant_a_db_url,
            employee_id=analyst_emp_id,
            department_id=tenant_a.departments["sales_2"],
            permission_codes=[
                ANALYSIS_DATASET_READ,
                ANALYSIS_CANVAS_READ,
                ANALYSIS_CANVAS_MANAGE,
                ANALYSIS_CANVAS_EXECUTE,
                ANALYSIS_PYTHON_AUTHOR,
            ],
        )

        # #307 金标准四条原始记录（A 批 + 列顺序完全颠倒的 B 批）
        batch_a_csv = "采集编号,城市,门店,价格\nR1,华东一城,甲,10\nR2,华东一城,甲,20\n"
        batch_b_reversed_csv = "价格,门店,城市,采集编号\n10,甲,华东一城,R1\n30,乙,华东一城,R3\n"
        # 另一份四条记录列顺序整体颠倒的独立文件集，验证列顺序颠倒结果完全一致
        all_reversed_csv = (
            "价格,门店,城市,采集编号\n10,甲,华东一城,R1\n20,甲,华东一城,R2\n10,甲,华东一城,R1\n30,乙,华东一城,R3\n"
        )

        t_engine = create_engine(tenant_a_db_url, poolclass=NullPool)
        app = create_app(settings=settings)
        try:
            with TestClient(app, base_url="https://testserver") as client:
                admin_a = _auth(
                    _login_tenant(client, username=tenant_a.initial_admin_username, tenant_id=tenant_a.tenant_id)
                )
                analyst_headers = _auth(
                    _login_tenant(client, username=analyst_acc.username, tenant_id=tenant_a.tenant_id)
                )
                with t_engine.connect() as conn:
                    admin_emp_id = conn.execute(
                        sa.select(Employee.id).where(Employee.account_id == tenant_a.initial_admin_account_id)
                    ).scalar_one()

                # 1. 创建持久文件集（A 批，v1）并追加列顺序颠倒的 B 批（input_version 升至 2）
                created = client.post(
                    f"{ANALYSIS}/datasets/file",
                    headers=admin_a,
                    json={
                        "name": "金标准门店采集表",
                        "original_filename": "batch_a.csv",
                        "batch_label": "A批",
                        "xlsx": _b64(batch_a_csv),
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": [
                            {"index": 1, "name": "采集编号", "kind": "dimension"},
                            {"index": 2, "name": "城市", "kind": "dimension"},
                            {"index": 3, "name": "门店", "kind": "dimension"},
                            {"index": 4, "name": "价格", "kind": "measure"},
                        ],
                    },
                )
                assert created.status_code == 200, created.text
                ds_id = created.json()["id"]

                appended = client.post(
                    f"{ANALYSIS}/datasets/{ds_id}/batches",
                    headers=admin_a,
                    json={
                        "expected_version": 1,
                        "original_filename": "batch_b_rev.csv",
                        "batch_label": "B批",
                        "xlsx": _b64(batch_b_reversed_csv),
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": [
                            {"index": 1, "name": "价格", "kind": "measure"},
                            {"index": 2, "name": "门店", "kind": "dimension"},
                            {"index": 3, "name": "城市", "kind": "dimension"},
                            {"index": 4, "name": "采集编号", "kind": "dimension"},
                        ],
                    },
                )
                assert appended.status_code == 200, appended.text
                assert appended.json()["input_version"] == 2
                assert appended.json()["total_rows"] == 4

                # 授权给赵磊（整表可读可运行）
                pol = client.put(
                    f"{ANALYSIS}/datasets/{ds_id}/policies",
                    headers=admin_a,
                    json={
                        "version": 2,
                        "policies": [
                            {
                                "project_id": None,
                                "grantee_type": "employee",
                                "grantee_id": str(admin_emp_id),
                                "effect": "allow",
                                "row_scope_mode": "all_rows",
                                "row_scope_config": {},
                                "field_policies": {},
                                "allowed_operations": ["read", "run", "edit", "code"],
                                "model_access_level": "summary",
                            },
                            {
                                "project_id": None,
                                "grantee_type": "employee",
                                "grantee_id": str(analyst_emp_id),
                                "effect": "allow",
                                "row_scope_mode": "all_rows",
                                "row_scope_config": {},
                                "field_policies": {},
                                "allowed_operations": ["read", "run", "code"],
                                "model_access_level": "summary",
                            },
                        ],
                    },
                )
                assert pol.status_code == 200, pol.text

                # 2. 保存包含双分支 + 公式 + SQL + 未签章 AI Python 草稿 + 图表的完整画布
                plan = _build_dual_branch_plan(
                    ds_id, collect_col="采集编号", store_col="门店", price_col="价格", include_python=True
                )
                saved = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=analyst_headers,
                    json={"name": "P1-07 双分支金标准与核查证据", "definition": plan},
                )
                assert saved.status_code == 200, saved.text
                c_id = saved.json()["id"]
                c_ver = saved.json()["version"]

                # 3. 未签章的 Python 节点运行必须被严格拒绝（403）
                unconfirmed_run = client.post(
                    f"{ANALYSIS}/canvases/{c_id}/execute",
                    headers=analyst_headers,
                    json={"run_id": str(uuid4()), "version": c_ver},
                )
                assert unconfirmed_run.status_code == 403
                assert "Python" in unconfirmed_run.json()["message"]

                # 4. 错误摘要确认被拒绝（422），提交匹配 SHA-256 完成 Python 代码签章确认
                py_code = 'def compute(df):\n    return df.with_columns((pl.col("价格") * 1.13).alias("py_taxed"))'
                sql_rec = 'SELECT avg("价格") FROM dataset'
                sql_eq = 'SELECT avg("store_avg") FROM dataset'
                bad_confirm = client.post(
                    f"{ANALYSIS}/canvases/{c_id}/python-nodes/py_tax/confirm",
                    headers=analyst_headers,
                    json={"version": c_ver, "code_sha256": "0" * 64},
                )
                assert bad_confirm.status_code == 422
                confirmed = client.post(
                    f"{ANALYSIS}/canvases/{c_id}/python-nodes/py_tax/confirm",
                    headers=analyst_headers,
                    json={"version": c_ver, "code_sha256": digest(py_code)},
                )
                assert confirmed.status_code == 200, confirmed.text
                c_ver = confirmed.json()["version"]

                # 5. 全量执行并核验全部双分支数值与每个节点的核查依据
                full_run_id = str(uuid4())
                run_resp = client.post(
                    f"{ANALYSIS}/canvases/{c_id}/execute",
                    headers=analyst_headers,
                    json={"run_id": full_run_id, "version": c_ver},
                )
                assert run_resp.status_code == 200, run_resp.text
                nodes_by_id = {n["node_id"]: n for n in run_resp.json()["nodes"]}

                # 核心数值金标准
                assert nodes_by_id["rec_agg"]["rows"] == [
                    {"cnt": 3, "total_price": pytest.approx(60.0), "record_avg": pytest.approx(20.0)}
                ]
                store_rows = sorted(nodes_by_id["by_store"]["rows"], key=lambda r: str(r["门店"]))
                assert store_rows == [
                    {"门店": "乙", "store_avg": pytest.approx(30.0)},
                    {"门店": "甲", "store_avg": pytest.approx(15.0)},
                ]
                assert nodes_by_id["eq_agg"]["rows"] == [{"equal_weight_avg": pytest.approx(22.5)}]
                assert sorted(r["taxed_price"] for r in nodes_by_id["tax_formula"]["rows"]) == pytest.approx(
                    [11.3, 22.6, 33.9]
                )
                diff_rows = sorted(nodes_by_id["diff_formula"]["rows"], key=lambda r: str(r["门店"]))
                assert diff_rows == [
                    {"门店": "乙", "store_avg": pytest.approx(30.0), "price_diff": pytest.approx(10.0)},
                    {"门店": "甲", "store_avg": pytest.approx(15.0), "price_diff": pytest.approx(-5.0)},
                ]
                assert len(nodes_by_id["store_chart"]["rows"]) == 2
                assert nodes_by_id["sql_rec"]["rows"] == [{"metric_0": pytest.approx(20.0)}]
                assert nodes_by_id["sql_eq"]["rows"] == [{"metric_0": pytest.approx(22.5)}]
                assert sorted(r["py_taxed"] for r in nodes_by_id["py_tax"]["rows"]) == pytest.approx([11.3, 22.6, 33.9])

                # 核查全部节点 node_evidence
                for nid, n_body in nodes_by_id.items():
                    ev = n_body["node_evidence"]
                    assert ev is not None, f"节点 {nid} 缺少 node_evidence"
                    assert ev["run_id"] == full_run_id
                    assert ev["node_id"] == nid
                    assert ev["execution_mode"] == "full"
                    assert ev["is_sample"] is False
                    assert ev["sample_limitation"] is None
                    assert ev["truncated"] is False
                    assert ev["source_versions"] == [
                        {
                            "dataset_id": ds_id,
                            "name": "金标准门店采集表",
                            "kind": "file",
                            "version": 3,
                            "input_version": 2,
                            "snapshot_reproducible": True,
                            "reproducibility_note": "持久文件数据集（输入版本 v2），同输入版本下可复算",
                        }
                    ]
                    # 核查依据严格不得携带业务原始行值
                    dumped = json.dumps(ev, ensure_ascii=False)
                    for raw_val in ("R1", "R2", "R3", "华东一城"):
                        assert raw_val not in dumped

                # 行数流转与差异精确断言（4 → 3，delta = -1）
                assert nodes_by_id["src"]["node_evidence"]["input_row_counts"] == {}
                assert nodes_by_id["src"]["node_evidence"]["output_row_count"] == 4
                assert nodes_by_id["src"]["node_evidence"]["row_delta"] is None

                assert nodes_by_id["dedup"]["node_evidence"]["input_row_counts"] == {"main": 4}
                assert nodes_by_id["dedup"]["node_evidence"]["output_row_count"] == 3
                assert nodes_by_id["dedup"]["node_evidence"]["row_delta"] == -1

                assert nodes_by_id["rec_agg"]["node_evidence"]["input_row_counts"] == {"main": 3}
                assert nodes_by_id["rec_agg"]["node_evidence"]["output_row_count"] == 1
                assert nodes_by_id["rec_agg"]["node_evidence"]["row_delta"] == -2

                assert nodes_by_id["by_store"]["node_evidence"]["input_row_counts"] == {"main": 3}
                assert nodes_by_id["by_store"]["node_evidence"]["output_row_count"] == 2
                assert nodes_by_id["by_store"]["node_evidence"]["row_delta"] == -1

                assert nodes_by_id["eq_agg"]["node_evidence"]["input_row_counts"] == {"main": 2}
                assert nodes_by_id["eq_agg"]["node_evidence"]["output_row_count"] == 1
                assert nodes_by_id["eq_agg"]["node_evidence"]["row_delta"] == -1

                # 代码 SHA-256 与公式/图表摘要断言
                assert any(
                    digest(sql_rec) in s for s in nodes_by_id["sql_rec"]["node_evidence"]["formula_or_metric_summary"]
                )
                assert any(
                    digest(sql_eq) in s for s in nodes_by_id["sql_eq"]["node_evidence"]["formula_or_metric_summary"]
                )
                assert any(
                    digest(py_code) in s for s in nodes_by_id["py_tax"]["node_evidence"]["formula_or_metric_summary"]
                )
                assert any(
                    "价格 * 1.13" in s for s in nodes_by_id["tax_formula"]["node_evidence"]["formula_or_metric_summary"]
                )
                assert any(
                    "柱状图" in s for s in nodes_by_id["store_chart"]["node_evidence"]["formula_or_metric_summary"]
                )

                # 6. 流式运行（NDJSON）同样逐端口返回 node_evidence
                stream_run_id = str(uuid4())
                stream_resp = client.post(
                    f"{ANALYSIS}/canvases/{c_id}/execute",
                    headers={**analyst_headers, "Accept": RUN_STREAM_MEDIA_TYPE},
                    json={"run_id": stream_run_id, "version": c_ver, "node_id": "eq_agg"},
                )
                assert stream_resp.status_code == 200
                frames = [json.loads(line) for line in stream_resp.text.splitlines() if line.strip()]
                port_frames = [f for f in frames if f["type"] == "port"]
                assert any(
                    f["node"]["node_id"] == "eq_agg"
                    and f["node"]["node_evidence"]["execution_mode"] == "full"
                    and f["node"]["node_evidence"]["run_id"] == stream_run_id
                    for f in port_frames
                )

                # 7. 结构推导（/schema）标记 schema_only
                schema_resp = client.post(
                    f"{ANALYSIS}/canvases/{c_id}/schema",
                    headers=analyst_headers,
                    json={"run_id": str(uuid4()), "version": c_ver, "node_id": "eq_agg"},
                )
                assert schema_resp.status_code == 200
                eq_schema_ev = schema_resp.json()["nodes"][0]["node_evidence"]
                assert eq_schema_ev["execution_mode"] == "schema_only"
                assert eq_schema_ev["is_sample"] is False
                assert eq_schema_ev["output_row_count"] == 0

                # 8. 预览接口（/draft/preview）强制标记 sample_preview、is_sample=True 且 sample_limitation 非空
                preview_branch = client.post(
                    f"{ANALYSIS}/draft/preview",
                    headers=analyst_headers,
                    json={
                        "canvas_id": c_id,
                        "version": c_ver,
                        "dataset_versions": {ds_id: 3},
                        "definition": plan,
                        "node_id": "eq_agg",
                        "port": "output",
                    },
                )
                assert preview_branch.status_code == 200, preview_branch.text
                for node_body in preview_branch.json()["nodes"]:
                    ev = node_body["node_evidence"]
                    assert ev["execution_mode"] == "sample_preview"
                    assert ev["is_sample"] is True
                    assert ev["sample_limitation"]
                    assert "不可作为全量结论" in ev["sample_limitation"]

                # 单数据集带 sample_size=2 预览：准确记录 4 → 2（delta = -2，truncated = True）
                preview_sample = client.post(
                    f"{ANALYSIS}/draft/preview",
                    headers=analyst_headers,
                    json={
                        "dataset_versions": {ds_id: 3},
                        "sample_size": 2,
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {"id": "src", "type": "dataset", "config_version": 1, "config": {"dataset_id": ds_id}}
                            ],
                            "edges": [],
                        },
                        "node_id": "src",
                        "port": "output",
                    },
                )
                assert preview_sample.status_code == 200, preview_sample.text
                sample_ev = preview_sample.json()["nodes"][0]["node_evidence"]
                assert sample_ev["execution_mode"] == "sample_preview"
                assert sample_ev["is_sample"] is True
                assert sample_ev["truncated"] is True
                assert sample_ev["input_row_counts"] == {"source": 4}
                assert sample_ev["output_row_count"] == 2
                assert sample_ev["row_delta"] == -2
                assert "2" in sample_ev["sample_limitation"]

                # 9. 列顺序完全颠倒的独立文件集得到完全一致的双分支结果（20.0 & 22.5）
                rev_created = client.post(
                    f"{ANALYSIS}/datasets/file",
                    headers=admin_a,
                    json={
                        "name": "列序颠倒对照集",
                        "original_filename": "all_reversed.csv",
                        "batch_label": "颠倒批",
                        "xlsx": _b64(all_reversed_csv),
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": [
                            {"index": 1, "name": "价格", "kind": "measure"},
                            {"index": 2, "name": "门店", "kind": "dimension"},
                            {"index": 3, "name": "城市", "kind": "dimension"},
                            {"index": 4, "name": "采集编号", "kind": "dimension"},
                        ],
                        "policies": [
                            {
                                "project_id": None,
                                "grantee_type": "employee",
                                "grantee_id": str(admin_emp_id),
                                "effect": "allow",
                                "row_scope_mode": "all_rows",
                                "row_scope_config": {},
                                "field_policies": {},
                                "allowed_operations": ["read", "run", "edit", "code", "export"],
                                "model_access_level": "summary",
                            }
                        ],
                    },
                )
                assert rev_created.status_code == 200, rev_created.text
                rev_ds_id = rev_created.json()["id"]
                rev_plan = _build_dual_branch_plan(
                    rev_ds_id, collect_col="采集编号", store_col="门店", price_col="价格", include_python=False
                )
                rev_canvas = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=admin_a,
                    json={"name": "列序颠倒双分支验证", "definition": rev_plan},
                )
                assert rev_canvas.status_code == 200, rev_canvas.text
                rev_run = client.post(
                    f"{ANALYSIS}/canvases/{rev_canvas.json()['id']}/execute",
                    headers=admin_a,
                    json={"run_id": str(uuid4()), "version": rev_canvas.json()["version"]},
                )
                assert rev_run.status_code == 200, rev_run.text
                rev_nodes = {n["node_id"]: n for n in rev_run.json()["nodes"]}
                assert rev_nodes["rec_agg"]["rows"][0]["record_avg"] == pytest.approx(20.0)
                assert rev_nodes["eq_agg"]["rows"][0]["equal_weight_avg"] == pytest.approx(22.5)
                assert rev_nodes["sql_rec"]["rows"][0]["metric_0"] == pytest.approx(20.0)
                assert rev_nodes["sql_eq"]["rows"][0]["metric_0"] == pytest.approx(22.5)
        finally:
            t_engine.dispose()
            asyncio.run(cleanup_golden_sample(sample))


def test_departmentless_market_table_evidence_truncation_and_security_rejections(
    platform_admin_url: str,
) -> None:
    """无部门市场表双分支、非快照提示、全量超 50 行截断区分、及 SQL/Python/涉人安全边界拒绝。"""
    ext_db_name = f"ext_p107_{uuid4().hex[:8]}"
    with (
        temporary_platform_database(platform_admin_url) as (_, url),
        _temporary_external_pg_db(
            platform_admin_url,
            db_name=ext_db_name,
            init_sql=[
                (
                    "CREATE TABLE market_golden ("
                    "collect_id TEXT NOT NULL, "
                    "store TEXT NOT NULL, "
                    "price NUMERIC(10, 2) NOT NULL)"
                ),
                (
                    "CREATE TABLE market_wide ("
                    "collect_id TEXT NOT NULL, "
                    "store TEXT NOT NULL, "
                    "price NUMERIC(10, 2) NOT NULL)"
                ),
            ],
        ) as (biz_host, biz_port, biz_db, biz_user, biz_pass),
    ):
        sample = asyncio.run(build_golden_sample(url))
        tenant_a = sample.tenants["A"]
        tenant_a_db_url = make_url(url).set(database=tenant_a.database_name).render_as_string(hide_password=False)
        settings = _make_settings(url, secrets.token_hex(32), generate_encryption_key())

        ext_engine = create_engine(make_url(platform_admin_url).set(database=biz_db), poolclass=NullPool)
        try:
            with ext_engine.begin() as conn:
                conn.exec_driver_sql(
                    "INSERT INTO market_golden (collect_id, store, price) VALUES "
                    "('R1', '甲', 10.0), ('R2', '甲', 20.0), ('R1', '甲', 10.0), ('R3', '乙', 30.0)"
                )
                rows_sql = ", ".join(f"('W{i}', '门店{i % 3}', {float(i + 1)})" for i in range(65))
                conn.exec_driver_sql(f"INSERT INTO market_wide (collect_id, store, price) VALUES {rows_sql}")
        finally:
            ext_engine.dispose()

        # 市场分析师（无 org:department:read / user:employee:read）
        analyst_acc = sample.accounts["赵磊"]
        analyst_emp_id = analyst_acc.employee_ids_by_tenant["A"]
        _grant_tenant_role(
            tenant_a_db_url,
            employee_id=analyst_emp_id,
            department_id=tenant_a.departments["sales_2"],
            permission_codes=[
                ANALYSIS_DATASET_READ,
                ANALYSIS_CANVAS_READ,
                ANALYSIS_CANVAS_MANAGE,
                ANALYSIS_CANVAS_EXECUTE,
            ],
        )
        # 组织权限用户（验证涉人边界）
        hr_acc = sample.accounts["李华"]
        hr_emp_id = hr_acc.employee_ids_by_tenant["A"]
        _grant_tenant_role(
            tenant_a_db_url,
            employee_id=hr_emp_id,
            department_id=tenant_a.departments["sales_1"],
            permission_codes=[
                DATA_SOURCE_MANAGE,
                ANALYSIS_DATASET_READ,
                ANALYSIS_DATASET_MANAGE,
                ANALYSIS_CANVAS_READ,
                ANALYSIS_CANVAS_MANAGE,
                ANALYSIS_CANVAS_EXECUTE,
                ORG_DEPARTMENT_READ,
                USER_EMPLOYEE_READ,
            ],
        )

        app = create_app(settings=settings)
        try:
            with TestClient(app, base_url="https://testserver") as client:
                hr_headers = _auth(_login_tenant(client, username=hr_acc.username, tenant_id=tenant_a.tenant_id))
                analyst_headers = _auth(
                    _login_tenant(client, username=analyst_acc.username, tenant_id=tenant_a.tenant_id)
                )

                # 1. 配置外部市场数据源并建两个无部门市场数据集（4行金标准表 + 65行截断验证表）
                ds_resp = client.post(
                    "/api/v1/tenant/data-sources",
                    headers=hr_headers,
                    json={
                        "code": "market_p107",
                        "name": "P1-07市场实时库",
                        "db_kind": "postgresql",
                        "host": biz_host,
                        "port": biz_port,
                        "database_name": biz_db,
                        "schema_name": "public",
                        "username": biz_user,
                        "password": biz_pass,
                        "ssl_mode": "disable",
                        "allowed_tables": ["market_golden", "market_wide"],
                    },
                )
                assert ds_resp.status_code == 201, ds_resp.text
                source_id = ds_resp.json()["id"]

                def _create_market_ds(name: str, table: str) -> str:
                    res = client.post(
                        f"{ANALYSIS}/datasets",
                        headers=hr_headers,
                        json={
                            "name": name,
                            "definition": {
                                "kind": "external",
                                "external": {
                                    "source_id": source_id,
                                    "table": table,
                                    "person_related": False,
                                    "columns": {
                                        "collect_id": "dimension",
                                        "store": "dimension",
                                        "price": "measure",
                                    },
                                },
                            },
                        },
                    )
                    assert res.status_code == 200, res.text
                    ds_id = res.json()["id"]
                    ver = client.get(f"{ANALYSIS}/datasets/{ds_id}/policies", headers=hr_headers).json()["version"]
                    pol = client.put(
                        f"{ANALYSIS}/datasets/{ds_id}/policies",
                        headers=hr_headers,
                        json={
                            "version": ver,
                            "policies": [
                                {
                                    "project_id": None,
                                    "grantee_type": "employee",
                                    "grantee_id": str(analyst_emp_id),
                                    "effect": "allow",
                                    "row_scope_mode": "all_rows",
                                    "row_scope_config": {},
                                    "field_policies": {},
                                    "allowed_operations": ["read", "run", "code"],
                                    "model_access_level": "summary",
                                }
                            ],
                        },
                    )
                    assert pol.status_code == 200, pol.text
                    return ds_id

                golden_ds_id = _create_market_ds("实时市场金标准表", "market_golden")
                wide_ds_id = _create_market_ds("实时市场宽表", "market_wide")

                # 2. 在无部门实时市场表上运行双分支 + 公式 + SQL + 图表，核验非快照声明
                market_plan = _build_dual_branch_plan(
                    golden_ds_id, collect_col="collect_id", store_col="store", price_col="price", include_python=False
                )
                m_canvas = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=analyst_headers,
                    json={"name": "实时市场表双分支", "definition": market_plan},
                )
                assert m_canvas.status_code == 200, m_canvas.text
                m_run = client.post(
                    f"{ANALYSIS}/canvases/{m_canvas.json()['id']}/execute",
                    headers=analyst_headers,
                    json={"run_id": str(uuid4()), "version": m_canvas.json()["version"]},
                )
                assert m_run.status_code == 200, m_run.text
                m_nodes = {n["node_id"]: n for n in m_run.json()["nodes"]}
                assert m_nodes["rec_agg"]["rows"][0]["record_avg"] == pytest.approx(20.0)
                assert m_nodes["eq_agg"]["rows"][0]["equal_weight_avg"] == pytest.approx(22.5)
                src_ref = m_nodes["eq_agg"]["node_evidence"]["source_versions"][0]
                assert src_ref["kind"] == "external"
                assert src_ref["input_version"] is None
                assert src_ref["snapshot_reproducible"] is False
                assert "未保存历史快照" in src_ref["reproducibility_note"]

                # 3. 65 行实时表全量执行：准确区分底层全量计算行数 65 与展示截断行数 50
                wide_canvas = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=analyst_headers,
                    json={
                        "name": "全量截断核查",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "src",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": wide_ds_id},
                                }
                            ],
                            "edges": [],
                        },
                    },
                )
                assert wide_canvas.status_code == 200, wide_canvas.text
                w_run = client.post(
                    f"{ANALYSIS}/canvases/{wide_canvas.json()['id']}/execute",
                    headers=analyst_headers,
                    json={"run_id": str(uuid4()), "version": wide_canvas.json()["version"]},
                )
                assert w_run.status_code == 200, w_run.text
                w_node = w_run.json()["nodes"][0]
                assert len(w_node["rows"]) == 50
                assert w_node["row_count"] == 65
                assert w_node["truncated"] is True
                w_ev = w_node["node_evidence"]
                assert w_ev["execution_mode"] == "full"
                assert w_ev["output_row_count"] == 65
                assert w_ev["truncated"] is True
                assert w_ev["is_sample"] is True
                assert "65" in w_ev["sample_limitation"]
                assert "50" in w_ev["sample_limitation"]

                # 4. 受限 SQL 写语句、多语句与越界表必须被严格拒绝
                for bad_sql in (
                    "DELETE FROM dataset",
                    "DROP TABLE dataset",
                    "SELECT count(*) FROM employees",
                    "SELECT count(*) FROM market_golden",
                    "SELECT count(*) FROM dataset; DROP TABLE dataset",
                ):
                    bad_canvas = client.post(
                        f"{ANALYSIS}/canvases",
                        headers=analyst_headers,
                        json={
                            "name": "非法SQL画布",
                            "definition": {
                                "schema_version": 2,
                                "nodes": [
                                    {
                                        "id": "src",
                                        "type": "dataset",
                                        "config_version": 1,
                                        "config": {"dataset_id": golden_ds_id},
                                    },
                                    {
                                        "id": "bad_sql",
                                        "type": "sql",
                                        "config_version": 1,
                                        "config": {"sql": bad_sql, "code_source": "user"},
                                    },
                                ],
                                "edges": [
                                    {
                                        "id": "e1",
                                        "source": "src",
                                        "source_port": "output",
                                        "target": "bad_sql",
                                        "target_port": "main",
                                        "ordinal": 0,
                                    }
                                ],
                            },
                        },
                    )
                    assert bad_canvas.status_code == 422, f"非法 SQL 未被拒绝：{bad_sql}"

                # 5. 涉人数据集（employees）非法二次聚合与明细样例预览必须被严格拒绝
                emp_ds = client.post(
                    f"{ANALYSIS}/datasets",
                    headers=hr_headers,
                    json={"name": "员工组织视图集", "definition": {"kind": "employees"}},
                )
                assert emp_ds.status_code == 200, emp_ds.text
                emp_ds_id = emp_ds.json()["id"]

                # 5a. 涉人数据集样本明细预览被拒绝（403）
                person_sample = client.post(
                    f"{ANALYSIS}/draft/preview",
                    headers=hr_headers,
                    json={
                        "dataset_versions": {emp_ds_id: 1},
                        "sample_size": 5,
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "src",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": emp_ds_id},
                                }
                            ],
                            "edges": [],
                        },
                        "node_id": "src",
                        "port": "output",
                    },
                )
                assert person_sample.status_code == 403

                # 5b. 涉人数据集保护汇总后再次二次聚合被拒绝（422 / regroup_forbidden）
                illegal_reagg = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=hr_headers,
                    json={
                        "name": "非法涉人二次聚合",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "src",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": emp_ds_id},
                                },
                                {
                                    "id": "agg1",
                                    "type": "aggregate",
                                    "config_version": 1,
                                    "config": {
                                        "groups": ["department_name"],
                                        "measures": [{"op": "distinct_person", "column": None, "alias": "people"}],
                                    },
                                },
                                {
                                    "id": "agg2",
                                    "type": "aggregate",
                                    "config_version": 1,
                                    "config": {
                                        "groups": [],
                                        "measures": [{"op": "avg", "column": "people", "alias": "avg_people"}],
                                    },
                                },
                            ],
                            "edges": [
                                {
                                    "id": "e1",
                                    "source": "src",
                                    "source_port": "output",
                                    "target": "agg1",
                                    "target_port": "main",
                                    "ordinal": 0,
                                },
                                {
                                    "id": "e2",
                                    "source": "agg1",
                                    "source_port": "output",
                                    "target": "agg2",
                                    "target_port": "main",
                                    "ordinal": 0,
                                },
                            ],
                        },
                    },
                )
                assert illegal_reagg.status_code == 422
                assert any(i["code"] == "regroup_forbidden" for i in illegal_reagg.json()["detail"]["issues"])

                # 5c. 涉人明细直接接公式被拒绝（422 / person_needs_aggregate）
                illegal_formula = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=hr_headers,
                    json={
                        "name": "非法涉人明细公式",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "src",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": emp_ds_id},
                                },
                                {
                                    "id": "f1",
                                    "type": "formula",
                                    "config_version": 1,
                                    "config": {"alias": "dept_len", "expression": "length(department_name)"},
                                },
                            ],
                            "edges": [
                                {
                                    "id": "e1",
                                    "source": "src",
                                    "source_port": "output",
                                    "target": "f1",
                                    "target_port": "main",
                                    "ordinal": 0,
                                }
                            ],
                        },
                    },
                )
                assert illegal_formula.status_code == 422
                assert any(i["code"] == "person_needs_aggregate" for i in illegal_formula.json()["detail"]["issues"])

                # 5d. 合法的涉人部门保护汇总运行：涉人明细节点不泄露行数，且组织视图标明非快照
                valid_person_canvas = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=hr_headers,
                    json={
                        "name": "合法涉人保护汇总",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "src",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": emp_ds_id},
                                },
                                {
                                    "id": "agg1",
                                    "type": "aggregate",
                                    "config_version": 1,
                                    "config": {
                                        "groups": ["department_name"],
                                        "measures": [{"op": "distinct_person", "column": None, "alias": "people"}],
                                    },
                                },
                            ],
                            "edges": [
                                {
                                    "id": "e1",
                                    "source": "src",
                                    "source_port": "output",
                                    "target": "agg1",
                                    "target_port": "main",
                                    "ordinal": 0,
                                }
                            ],
                        },
                    },
                )
                assert valid_person_canvas.status_code == 200, valid_person_canvas.text
                p_run = client.post(
                    f"{ANALYSIS}/canvases/{valid_person_canvas.json()['id']}/execute",
                    headers=hr_headers,
                    json={"run_id": str(uuid4()), "version": valid_person_canvas.json()["version"]},
                )
                assert p_run.status_code == 200, p_run.text
                p_nodes = {n["node_id"]: n for n in p_run.json()["nodes"]}
                assert p_nodes["src"]["node_evidence"]["execution_mode"] == "schema_only"
                assert p_nodes["src"]["node_evidence"]["output_row_count"] == 0
                assert p_nodes["src"]["node_evidence"]["input_row_counts"] == {}
                assert p_nodes["agg1"]["node_evidence"]["input_row_counts"] == {}
                assert p_nodes["agg1"]["node_evidence"]["source_versions"][0]["snapshot_reproducible"] is False
        finally:
            asyncio.run(cleanup_golden_sample(sample))
