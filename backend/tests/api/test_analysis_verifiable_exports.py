"""后端可复核 Excel/CSV 分析导出、二次复核下载、源数据重算验证与反例隔离测试（P1-10 / #317）。"""

import asyncio
import base64
import csv
import io
import secrets
from uuid import UUID, uuid4

import openpyxl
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
    DATA_SOURCE_MANAGE,
    ORG_DEPARTMENT_READ,
)
from app.auth.tenant_audit import TenantAuditAction
from app.core.errors import ErrorCode
from app.core.secret_box import generate_encryption_key
from app.db.tenant.analysis import AnalysisExport
from app.db.tenant.audit import TenantAuditEvent
from app.db.tenant.files import FileCategory, FileStatus, StoredFile, TenantStorageUsage
from app.main import create_app
from tests.api.test_analysis_chat import ANALYSIS
from tests.api.test_analysis_projects_and_policies_api import _grant_tenant_role
from tests.api.test_data_sources import _auth, _login_tenant, _make_settings, _temporary_external_pg_db
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import build_golden_sample, cleanup_golden_sample


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def test_persistent_file_dataset_verifiable_xlsx_and_csv_exports_with_formula_defense_and_full_rows(
    platform_admin_url: str,
) -> None:
    """持久文件集生成双工作表 Excel 与 UTF-8-SIG CSV：校验 65 行全量计算、公式注入转义与配额扣减。"""
    with temporary_platform_database(platform_admin_url) as (_, url):
        sample = asyncio.run(build_golden_sample(url))
        tenant_a = sample.tenants["A"]
        tenant_a_db_url = make_url(url).set(database=tenant_a.database_name).render_as_string(hide_password=False)
        settings = _make_settings(url, secrets.token_hex(32), generate_encryption_key())

        analyst_acc = sample.accounts["赵磊"]
        analyst_emp_id = analyst_acc.employee_ids_by_tenant["A"]
        _grant_tenant_role(
            tenant_a_db_url,
            employee_id=analyst_emp_id,
            department_id=tenant_a.departments["sales_1"],
            permission_codes=[
                ANALYSIS_DATASET_READ,
                ANALYSIS_DATASET_MANAGE,
                ANALYSIS_CANVAS_READ,
                ANALYSIS_CANVAS_MANAGE,
                ANALYSIS_CANVAS_EXECUTE,
            ],
        )

        # 构造 65 行（超过在线预览 50 行截断），首 4 行嵌入四类公式注入载荷与合法负数值
        csv_lines = ["collect_id,city,note,price"]
        csv_lines.append('R001,华东一城,"=SUM(A1:A2)",-12.5')
        csv_lines.append('R002,华东一城,"+cmd| /C calc!A0",20.0')
        csv_lines.append('R003,华东一城,"-1+1",30.0')
        csv_lines.append('R004,华东一城,"@SUM(1,2)",40.0')
        csv_lines.extend(f"R{idx:03d},华东一城,正常门店_{idx},{10.0 + idx}" for idx in range(5, 66))
        csv_text = "\n".join(csv_lines) + "\n"

        app = create_app(settings=settings)
        try:
            with TestClient(app, base_url="https://testserver") as client:
                headers = _auth(_login_tenant(client, username=analyst_acc.username, tenant_id=tenant_a.tenant_id))

                ds_resp = client.post(
                    f"{ANALYSIS}/datasets/file",
                    headers=headers,
                    json={
                        "name": "门店采集持久文件集",
                        "original_filename": "survey_65.csv",
                        "batch_label": "第一批",
                        "xlsx": _b64(csv_text),
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": [
                            {"index": 1, "name": "collect_id", "kind": "dimension"},
                            {"index": 2, "name": "city", "kind": "dimension"},
                            {"index": 3, "name": "note", "kind": "dimension"},
                            {"index": 4, "name": "price", "kind": "measure"},
                        ],
                    },
                )
                assert ds_resp.status_code == 200, ds_resp.text
                dataset_id = ds_resp.json()["id"]
                dataset_ver = ds_resp.json()["version"]

                canvas_resp = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=headers,
                    json={
                        "name": "持久文件明细排序导出画布",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "src",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": dataset_id},
                                },
                                {
                                    "id": "ordered",
                                    "type": "sort",
                                    "config_version": 1,
                                    "config": {"column": "collect_id", "descending": False},
                                },
                            ],
                            "edges": [
                                {
                                    "id": "e1",
                                    "source": "src",
                                    "source_port": "output",
                                    "target": "ordered",
                                    "target_port": "main",
                                    "ordinal": 0,
                                }
                            ],
                        },
                    },
                )
                assert canvas_resp.status_code == 200, canvas_resp.text
                canvas_id = canvas_resp.json()["id"]

                # 1. 生成可复核 Excel 导出
                xlsx_exp = client.post(
                    f"{ANALYSIS}/canvases/{canvas_id}/exports",
                    headers=headers,
                    json={"version": 1, "node_id": "ordered", "port": "output", "export_format": "xlsx"},
                )
                assert xlsx_exp.status_code == 200, xlsx_exp.text
                xlsx_data = xlsx_exp.json()
                assert xlsx_data["row_count"] == 65
                assert xlsx_data["export_format"] == "xlsx"
                assert xlsx_data["evidence"]["canvas_version"] == 1
                assert xlsx_data["evidence"]["node_id"] == "ordered"
                assert xlsx_data["evidence"]["order_sensitive"] is True
                assert len(xlsx_data["result_sha256"]) == 64
                assert len(xlsx_data["evidence"]["sources"]) == 1
                assert xlsx_data["evidence"]["sources"][0]["input_version"] == 1

                # 下载并用 openpyxl 读回校验双工作表、全量 65 行与公式注入转义
                dl_xlsx = client.get(f"{ANALYSIS}/exports/{xlsx_data['id']}/download", headers=headers)
                assert dl_xlsx.status_code == 200, dl_xlsx.text
                assert dl_xlsx.headers["x-content-type-options"] == "nosniff"
                assert "attachment" in dl_xlsx.headers["content-disposition"]

                wb = openpyxl.load_workbook(io.BytesIO(dl_xlsx.content), data_only=False)
                assert wb.sheetnames == ["分析结果", "复核依据"]

                ws_res = wb["分析结果"]
                rows = list(ws_res.iter_rows(values_only=True))
                # 第 1 行水印，第 2 行表头，后 65 行数据
                assert len(rows) == 67
                assert "导出人：" in str(rows[0][0])
                header = [str(c) for c in rows[1]]
                assert set(header) == {"collect_id", "city", "note", "price"}
                idx_id = header.index("collect_id")
                idx_note = header.index("note")
                idx_price = header.index("price")
                assert rows[2][idx_id] == "R001"
                assert rows[2][idx_note] == "'=SUM(A1:A2)"
                # 合法负数数值保持数字类型而非字符串
                assert rows[2][idx_price] == pytest.approx(-12.5)
                assert isinstance(rows[2][idx_price], (int, float))
                assert str(rows[3][idx_note]).startswith("'+cmd|")
                assert rows[4][idx_note] == "'-1+1"
                assert rows[5][idx_note] == "'@SUM(1,2)"
                assert rows[66][idx_id] == "R065"

                ws_ev = wb["复核依据"]
                ev_map = {str(r[0]): str(r[1]) for r in ws_ev.iter_rows(values_only=True) if r and r[0]}
                assert ev_map["导出编号"] == xlsx_data["id"]
                assert ev_map["画布版本"] == "1"
                assert ev_map["目标节点"] == "ordered"
                assert ev_map["导出行数"] == "65"
                assert ev_map["结果规范化 SHA-256"] == xlsx_data["result_sha256"]
                assert '"input_version": 1' in ev_map["依赖来源 1"]

                # 2. 生成可复核 CSV 导出并校验 UTF-8-SIG 与公式转义，且与 Excel 的规范化结果哈希完全一致
                csv_exp = client.post(
                    f"{ANALYSIS}/canvases/{canvas_id}/exports",
                    headers=headers,
                    json={"version": 1, "node_id": "ordered", "port": "output", "export_format": "csv"},
                )
                assert csv_exp.status_code == 200, csv_exp.text
                csv_data = csv_exp.json()
                assert csv_data["row_count"] == 65
                assert csv_data["result_sha256"] == xlsx_data["result_sha256"]

                dl_csv = client.get(f"{ANALYSIS}/exports/{csv_data['id']}/download", headers=headers)
                assert dl_csv.status_code == 200, dl_csv.text
                assert dl_csv.content.startswith(b"\xef\xbb\xbf")
                parsed_csv = list(csv.reader(io.StringIO(dl_csv.content.decode("utf-8-sig"))))
                assert len(parsed_csv) == 66
                csv_header = parsed_csv[0]
                assert set(csv_header) == {"collect_id", "city", "note", "price"}
                c_note = csv_header.index("note")
                c_price = csv_header.index("price")
                assert parsed_csv[1][c_note] == "'=SUM(A1:A2)"
                assert parsed_csv[1][c_price] == "-12.5"
                assert parsed_csv[2][c_note].startswith("'+cmd|")
                assert parsed_csv[3][c_note] == "'-1+1"
                assert parsed_csv[4][c_note] == "'@SUM(1,2)"

                # 3. 核对租户托管文件绑定、配额计量与审计记录
                eng = create_engine(tenant_a_db_url, poolclass=NullPool)
                try:
                    with eng.connect() as conn:
                        sf_rows = conn.execute(
                            sa.select(
                                StoredFile.category,
                                StoredFile.status,
                                StoredFile.bound_object_type,
                                StoredFile.bound_object_id,
                                StoredFile.size_bytes,
                            ).where(StoredFile.bound_object_type == "analysis_export")
                        ).all()
                        assert len(sf_rows) == 2
                        assert {r[3] for r in sf_rows} == {xlsx_data["id"], csv_data["id"]}
                        assert all(
                            r[0] == FileCategory.EXPORT.value and r[1] == FileStatus.BOUND.value for r in sf_rows
                        )

                        usage = conn.execute(
                            sa.select(TenantStorageUsage.used_bytes, TenantStorageUsage.file_count)
                        ).one()
                        assert usage[0] > 0
                        assert usage[1] >= 3  # 1 个文件批次 Parquet + 2 个导出文件

                        audit_actions = list(
                            conn.execute(
                                sa.select(TenantAuditEvent.action, TenantAuditEvent.outcome).where(
                                    TenantAuditEvent.action.in_(
                                        [
                                            TenantAuditAction.ANALYSIS_EXPORT_CREATE.value,
                                            TenantAuditAction.ANALYSIS_EXPORT_DOWNLOAD.value,
                                        ]
                                    )
                                )
                            ).all()
                        )
                        assert (TenantAuditAction.ANALYSIS_EXPORT_CREATE.value, "allowed") in audit_actions
                        assert (TenantAuditAction.ANALYSIS_EXPORT_DOWNLOAD.value, "allowed") in audit_actions
                finally:
                    eng.dispose()

                # 4. 向持久文件数据集追加新批次使 input_version 变更后，旧版本导出下载立即被 409 EXPORT_STALE 拒绝
                append_resp = client.post(
                    f"{ANALYSIS}/datasets/{dataset_id}/batches",
                    headers=headers,
                    json={
                        "expected_version": dataset_ver,
                        "original_filename": "survey_b2.csv",
                        "batch_label": "第二批",
                        "xlsx": _b64("collect_id,city,note,price\nR066,华东一城,新增行,99.0\n"),
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": [
                            {"index": 1, "name": "collect_id", "kind": "dimension"},
                            {"index": 2, "name": "city", "kind": "dimension"},
                            {"index": 3, "name": "note", "kind": "dimension"},
                            {"index": 4, "name": "price", "kind": "measure"},
                        ],
                    },
                )
                assert append_resp.status_code == 200, append_resp.text

                stale_dl = client.get(f"{ANALYSIS}/exports/{xlsx_data['id']}/download", headers=headers)
                assert stale_dl.status_code == 409, stale_dl.text
                assert stale_dl.json()["code"] == ErrorCode.EXPORT_STALE.value
        finally:
            asyncio.run(cleanup_golden_sample(sample))


def test_temp_excel_node_canvas_is_rejected_for_verifiable_persistent_export(
    platform_admin_url: str,
) -> None:
    """含未持久化零落盘临时 excel 节点的画布请求生成可复核持久导出时，必须返回 422 明确拒绝。"""
    with temporary_platform_database(platform_admin_url) as (_, url):
        sample = asyncio.run(build_golden_sample(url))
        tenant_a = sample.tenants["A"]
        tenant_a_db_url = make_url(url).set(database=tenant_a.database_name).render_as_string(hide_password=False)
        settings = _make_settings(url, secrets.token_hex(32), generate_encryption_key())

        analyst_acc = sample.accounts["赵磊"]
        analyst_emp_id = analyst_acc.employee_ids_by_tenant["A"]
        _grant_tenant_role(
            tenant_a_db_url,
            employee_id=analyst_emp_id,
            department_id=tenant_a.departments["sales_1"],
            permission_codes=[
                ANALYSIS_DATASET_READ,
                ANALYSIS_CANVAS_READ,
                ANALYSIS_CANVAS_MANAGE,
                ANALYSIS_CANVAS_EXECUTE,
            ],
        )

        app = create_app(settings=settings)
        try:
            with TestClient(app, base_url="https://testserver") as client:
                headers = _auth(_login_tenant(client, username=analyst_acc.username, tenant_id=tenant_a.tenant_id))

                canvas_resp = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=headers,
                    json={
                        "name": "临时零落盘表格画布",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "tmp_excel",
                                    "type": "excel",
                                    "config_version": 1,
                                    "config": {"columns": {"city": "dimension", "price": "measure"}},
                                }
                            ],
                            "edges": [],
                        },
                    },
                )
                assert canvas_resp.status_code == 200, canvas_resp.text
                canvas_id = canvas_resp.json()["id"]

                rejected = client.post(
                    f"{ANALYSIS}/canvases/{canvas_id}/exports",
                    headers=headers,
                    json={"version": 1, "node_id": "tmp_excel", "port": "output", "export_format": "xlsx"},
                )
                assert rejected.status_code == 422, rejected.text
                body = rejected.json()
                assert body["code"] == ErrorCode.VALIDATION_FAILED.value
                assert body["detail"]["reason"] == "temp_excel_not_exportable"
                assert "未持久化临时表格" in body["message"]

                # 确认未写入任何导出记录
                eng = create_engine(tenant_a_db_url, poolclass=NullPool)
                try:
                    with eng.connect() as conn:
                        cnt = conn.execute(sa.select(sa.func.count()).select_from(AnalysisExport)).scalar_one()
                        assert cnt == 0
                finally:
                    eng.dispose()
        finally:
            asyncio.run(cleanup_golden_sample(sample))


def test_external_market_export_revocation_field_hiding_verify_and_cross_tenant_isolation(
    platform_admin_url: str,
) -> None:
    """无部门市场外表全链路：
    1. 无 export 权限禁止导出，授予区域限行 export 后导出仅含获准区域；
    2. 撤销来源 export 权限、隐藏导出列或收窄行级范围后，原导出下载立即返回 403 并记拒绝审计；
    3. 第二位授权充分用户从源数据重算复核返回 verified=True 且哈希一致；
    4. 权限更窄用户重算复核返回 verified=False 且绝不泄露超出其范围的原始行数/哈希/数据；
    5. 源表数据变化后重算复核标明 data_changed；
    6. 跨租户不可列举、下载或复核他租户导出。
    """
    ext_db_name = f"ext_p110_{uuid4().hex[:8]}"
    with (
        temporary_platform_database(platform_admin_url) as (_, url),
        _temporary_external_pg_db(
            platform_admin_url,
            db_name=ext_db_name,
            init_sql=[
                (
                    "CREATE TABLE market_price_survey ("
                    "collect_id TEXT NOT NULL, "
                    "city TEXT NOT NULL, "
                    "store TEXT NOT NULL, "
                    "price NUMERIC(10, 2) NOT NULL)"
                )
            ],
        ) as (biz_host, biz_port, biz_db, biz_user, biz_pass),
    ):
        sample = asyncio.run(build_golden_sample(url))
        tenant_a = sample.tenants["A"]
        tenant_b = sample.tenants["B"]
        tenant_a_db_url = make_url(url).set(database=tenant_a.database_name).render_as_string(hide_password=False)
        settings = _make_settings(url, secrets.token_hex(32), generate_encryption_key())

        ext_engine = create_engine(make_url(platform_admin_url).set(database=biz_db), poolclass=NullPool)
        try:
            with ext_engine.begin() as conn:
                conn.exec_driver_sql(
                    "INSERT INTO market_price_survey (collect_id, city, store, price) VALUES "
                    "('R1', '华东一城', '甲', 10.0), "
                    "('R2', '华东一城', '甲', 20.0), "
                    "('R3', '华东一城', '乙', 30.0), "
                    "('R4', '华南二城', '丙', 90.0)"
                )
        finally:
            ext_engine.dispose()

        mgr_acc = sample.accounts["李华"]
        mgr_emp_id = mgr_acc.employee_ids_by_tenant["A"]
        analyst1_acc = sample.accounts["赵磊"]
        analyst1_emp_id = analyst1_acc.employee_ids_by_tenant["A"]
        analyst2_acc = sample.accounts["王芳"]
        analyst2_emp_id = analyst2_acc.employee_ids_by_tenant["A"]
        narrow_acc = sample.accounts["张明"]
        narrow_emp_id = narrow_acc.employee_ids_by_tenant["A"]
        hidden_col_acc = sample.accounts["陈静"]
        hidden_col_emp_id = hidden_col_acc.employee_ids_by_tenant["A"]

        _grant_tenant_role(
            tenant_a_db_url,
            employee_id=mgr_emp_id,
            department_id=tenant_a.departments["sales_1"],
            permission_codes=[
                DATA_SOURCE_MANAGE,
                ANALYSIS_DATASET_READ,
                ANALYSIS_DATASET_MANAGE,
                ANALYSIS_CANVAS_READ,
                ANALYSIS_CANVAS_MANAGE,
                ANALYSIS_CANVAS_EXECUTE,
            ],
        )
        for emp_id in (analyst1_emp_id, analyst2_emp_id, narrow_emp_id, hidden_col_emp_id):
            _grant_tenant_role(
                tenant_a_db_url,
                employee_id=emp_id,
                department_id=tenant_a.departments["sales_2"],
                permission_codes=[
                    ANALYSIS_DATASET_READ,
                    ANALYSIS_CANVAS_READ,
                    ANALYSIS_CANVAS_MANAGE,
                    ANALYSIS_CANVAS_EXECUTE,
                ],
            )

        app = create_app(settings=settings)
        try:
            with TestClient(app, base_url="https://testserver") as client:
                mgr_headers = _auth(_login_tenant(client, username=mgr_acc.username, tenant_id=tenant_a.tenant_id))
                a1_headers = _auth(_login_tenant(client, username=analyst1_acc.username, tenant_id=tenant_a.tenant_id))
                a2_headers = _auth(_login_tenant(client, username=analyst2_acc.username, tenant_id=tenant_a.tenant_id))
                narrow_headers = _auth(
                    _login_tenant(client, username=narrow_acc.username, tenant_id=tenant_a.tenant_id)
                )
                hidden_headers = _auth(
                    _login_tenant(client, username=hidden_col_acc.username, tenant_id=tenant_a.tenant_id)
                )
                tb_admin_headers = _auth(
                    _login_tenant(client, username=tenant_b.initial_admin_username, tenant_id=tenant_b.tenant_id)
                )

                # 1. 创建无部门市场外表数据源与数据集
                ds_src = client.post(
                    "/api/v1/tenant/data-sources",
                    headers=mgr_headers,
                    json={
                        "code": "p110_market_db",
                        "name": "市场报价外部库",
                        "db_kind": "postgresql",
                        "host": biz_host,
                        "port": biz_port,
                        "database_name": biz_db,
                        "schema_name": "public",
                        "username": biz_user,
                        "password": biz_pass,
                        "ssl_mode": "disable",
                        "allowed_tables": ["market_price_survey"],
                    },
                )
                assert ds_src.status_code == 201, ds_src.text
                source_id = ds_src.json()["id"]

                ds_created = client.post(
                    f"{ANALYSIS}/datasets",
                    headers=mgr_headers,
                    json={
                        "name": "无部门市场报价外表",
                        "definition": {
                            "kind": "external",
                            "external": {
                                "source_id": source_id,
                                "table": "market_price_survey",
                                "person_related": False,
                                "columns": {
                                    "collect_id": "dimension",
                                    "city": "dimension",
                                    "store": "dimension",
                                    "price": "measure",
                                },
                            },
                        },
                    },
                )
                assert ds_created.status_code == 200, ds_created.text
                dataset_id = ds_created.json()["id"]

                def _put_policies(policies: list[dict[str, object]]) -> None:
                    ver = client.get(f"{ANALYSIS}/datasets/{dataset_id}/policies", headers=mgr_headers).json()[
                        "version"
                    ]
                    resp = client.put(
                        f"{ANALYSIS}/datasets/{dataset_id}/policies",
                        headers=mgr_headers,
                        json={"version": ver, "policies": policies},
                    )
                    assert resp.status_code == 200, resp.text

                # 2. 先给分析师 1 仅授华东一城 read + run（不含 export），验证导出被 403 拒绝
                _put_policies(
                    [
                        {
                            "project_id": None,
                            "grantee_type": "employee",
                            "grantee_id": str(analyst1_emp_id),
                            "effect": "allow",
                            "row_scope_mode": "business_key",
                            "row_scope_config": {"column": "city", "values": ["华东一城"]},
                            "field_policies": {},
                            "allowed_operations": ["read", "run"],
                            "model_access_level": "summary",
                        }
                    ]
                )

                canvas_resp = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=a1_headers,
                    json={
                        "name": "市场报价城市汇总画布",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "src",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": dataset_id},
                                },
                                {
                                    "id": "agg",
                                    "type": "aggregate",
                                    "config_version": 1,
                                    "config": {
                                        "groups": ["city"],
                                        "measures": [
                                            {"op": "count", "column": None, "alias": "cnt"},
                                            {"op": "sum", "column": "price", "alias": "total_price"},
                                            {"op": "avg", "column": "price", "alias": "avg_price"},
                                        ],
                                    },
                                },
                            ],
                            "edges": [
                                {
                                    "id": "e1",
                                    "source": "src",
                                    "source_port": "output",
                                    "target": "agg",
                                    "target_port": "main",
                                    "ordinal": 0,
                                }
                            ],
                        },
                    },
                )
                assert canvas_resp.status_code == 200, canvas_resp.text
                canvas_id = canvas_resp.json()["id"]

                no_export_perm = client.post(
                    f"{ANALYSIS}/canvases/{canvas_id}/exports",
                    headers=a1_headers,
                    json={"version": 1, "node_id": "agg", "port": "output", "export_format": "xlsx"},
                )
                assert no_export_perm.status_code == 403, no_export_perm.text
                assert no_export_perm.json()["code"] == ErrorCode.PERMISSION_DENIED.value

                # 3. 授予区域受限用户（分析师 1）华东一城 export 权限：导出只含华东一城（3 条 / 合计 60 / 均价 20）
                _put_policies(
                    [
                        {
                            "project_id": None,
                            "grantee_type": "employee",
                            "grantee_id": str(analyst1_emp_id),
                            "effect": "allow",
                            "row_scope_mode": "business_key",
                            "row_scope_config": {"column": "city", "values": ["华东一城"]},
                            "field_policies": {},
                            "allowed_operations": ["read", "run", "export"],
                            "model_access_level": "summary",
                        }
                    ]
                )
                east_exp = client.post(
                    f"{ANALYSIS}/canvases/{canvas_id}/exports",
                    headers=a1_headers,
                    json={"version": 1, "node_id": "agg", "port": "output", "export_format": "csv"},
                )
                assert east_exp.status_code == 200, east_exp.text
                east_export_id = east_exp.json()["id"]
                assert east_exp.json()["row_count"] == 1

                east_dl = client.get(f"{ANALYSIS}/exports/{east_export_id}/download", headers=a1_headers)
                assert east_dl.status_code == 200, east_dl.text
                east_csv_text = east_dl.content.decode("utf-8-sig")
                assert "华东一城" in east_csv_text
                assert "60" in east_csv_text
                assert "华南二城" not in east_csv_text
                assert "90" not in east_csv_text

                # 4. 撤权与字段隐藏反例：
                # 4a) 撤销 export 权限后，原导出下载链接立即返回 403 拒绝交付
                _put_policies(
                    [
                        {
                            "project_id": None,
                            "grantee_type": "employee",
                            "grantee_id": str(analyst1_emp_id),
                            "effect": "allow",
                            "row_scope_mode": "business_key",
                            "row_scope_config": {"column": "city", "values": ["华东一城"]},
                            "field_policies": {},
                            "allowed_operations": ["read", "run"],
                            "model_access_level": "summary",
                        }
                    ]
                )
                revoked_dl = client.get(f"{ANALYSIS}/exports/{east_export_id}/download", headers=a1_headers)
                assert revoked_dl.status_code == 403, revoked_dl.text
                assert revoked_dl.json()["code"] == ErrorCode.PERMISSION_DENIED.value

                # 4b) 恢复 export 但隐藏 price 列后，原导出下载链接立即返回 403 拒绝交付
                _put_policies(
                    [
                        {
                            "project_id": None,
                            "grantee_type": "employee",
                            "grantee_id": str(analyst1_emp_id),
                            "effect": "allow",
                            "row_scope_mode": "business_key",
                            "row_scope_config": {"column": "city", "values": ["华东一城"]},
                            "field_policies": {"price": "hide"},
                            "allowed_operations": ["read", "run", "export"],
                            "model_access_level": "summary",
                        }
                    ]
                )
                hidden_dl = client.get(f"{ANALYSIS}/exports/{east_export_id}/download", headers=a1_headers)
                assert hidden_dl.status_code == 403, hidden_dl.text
                assert hidden_dl.json()["code"] == ErrorCode.PERMISSION_DENIED.value
                assert hidden_dl.json()["detail"]["reason"] == "field_policy_degraded"

                # 确认两次拒绝均写入租户审计日志
                eng = create_engine(tenant_a_db_url, poolclass=NullPool)
                try:
                    with eng.connect() as conn:
                        denied_rows = conn.execute(
                            sa.select(TenantAuditEvent.denied_reason).where(
                                TenantAuditEvent.action == TenantAuditAction.ANALYSIS_EXPORT_DOWNLOAD.value,
                                TenantAuditEvent.outcome == "denied",
                                TenantAuditEvent.target_id == str(UUID(east_export_id)),
                            )
                        ).all()
                        denied_reasons = {r[0] for r in denied_rows}
                        assert "field_policy_degraded" in denied_reasons
                        assert len(denied_rows) >= 2
                finally:
                    eng.dispose()

                # 5. 全区域导出 + 共享画布给三位同事，测试第二位授权充分用户重算复核 & 权限更窄用户防泄露
                _put_policies(
                    [
                        {
                            "project_id": None,
                            "grantee_type": "employee",
                            "grantee_id": str(analyst1_emp_id),
                            "effect": "allow",
                            "row_scope_mode": "all_rows",
                            "row_scope_config": {},
                            "field_policies": {},
                            "allowed_operations": ["read", "run", "export"],
                            "model_access_level": "summary",
                        },
                        {
                            "project_id": None,
                            "grantee_type": "employee",
                            "grantee_id": str(analyst2_emp_id),
                            "effect": "allow",
                            "row_scope_mode": "all_rows",
                            "row_scope_config": {},
                            "field_policies": {},
                            "allowed_operations": ["read", "run"],
                            "model_access_level": "summary",
                        },
                        {
                            "project_id": None,
                            "grantee_type": "employee",
                            "grantee_id": str(narrow_emp_id),
                            "effect": "allow",
                            "row_scope_mode": "business_key",
                            "row_scope_config": {"column": "city", "values": ["华东一城"]},
                            "field_policies": {},
                            "allowed_operations": ["read", "run"],
                            "model_access_level": "summary",
                        },
                        {
                            "project_id": None,
                            "grantee_type": "employee",
                            "grantee_id": str(hidden_col_emp_id),
                            "effect": "allow",
                            "row_scope_mode": "all_rows",
                            "row_scope_config": {},
                            "field_policies": {"price": "hide"},
                            "allowed_operations": ["read", "run"],
                            "model_access_level": "summary",
                        },
                    ]
                )
                grant_canvas = client.put(
                    f"{ANALYSIS}/internal-shares/canvas/{canvas_id}",
                    headers=a1_headers,
                    json={
                        "expected_version": 1,
                        "items": [
                            {
                                "grantee_type": "employee",
                                "grantee_id": str(gid),
                                "can_view": True,
                                "can_interact": True,
                                "can_run": True,
                                "can_edit": False,
                                "can_export": True,
                                "can_reshare": False,
                            }
                            for gid in (analyst2_emp_id, narrow_emp_id, hidden_col_emp_id)
                        ],
                    },
                )
                assert grant_canvas.status_code == 200, grant_canvas.text
                canvas_ver = grant_canvas.json()["asset_version"]

                full_exp = client.post(
                    f"{ANALYSIS}/canvases/{canvas_id}/exports",
                    headers=a1_headers,
                    json={"version": canvas_ver, "node_id": "agg", "port": "output", "export_format": "xlsx"},
                )
                assert full_exp.status_code == 200, full_exp.text
                full_export_id = full_exp.json()["id"]
                full_hash = full_exp.json()["result_sha256"]
                assert full_exp.json()["row_count"] == 2  # 华东一城 + 华南二城

                # 第二位用户（王芳）仅持数据集 read/run、缺少 export（BL-055 / ADR 0027）：
                # 1) 导出列表必须隐藏该导出以防无导出权时暴露文件名/行数/哈希；
                # 2) 直接下载返回 403（缺少来源 export 授权）；
                # 3) 合法运行者仍可通过 verify 端点从源数据重算复核一致性。
                list_for_a2 = client.get(f"{ANALYSIS}/exports", headers=a2_headers, params={"canvas_id": canvas_id})
                assert list_for_a2.status_code == 200, list_for_a2.text
                assert all(item["id"] != full_export_id for item in list_for_a2.json()["items"])
                assert full_hash not in list_for_a2.text

                a2_dl = client.get(f"{ANALYSIS}/exports/{full_export_id}/download", headers=a2_headers)
                assert a2_dl.status_code == 403, a2_dl.text
                assert a2_dl.json()["code"] == ErrorCode.PERMISSION_DENIED.value
                assert a2_dl.json()["detail"]["reason"] != "only_owner_can_download"

                # 行范围更窄用户（张明）与隐藏字段用户（陈静）调用列表接口不得看到超范围全量导出，
                # 防止绕过 verify 泄露行数或哈希
                list_for_narrow = client.get(
                    f"{ANALYSIS}/exports",
                    headers=narrow_headers,
                    params={"canvas_id": canvas_id},
                )
                assert list_for_narrow.status_code == 200, list_for_narrow.text
                assert all(item["id"] != full_export_id for item in list_for_narrow.json()["items"])
                assert full_hash not in list_for_narrow.text

                list_for_hidden = client.get(
                    f"{ANALYSIS}/exports",
                    headers=hidden_headers,
                    params={"canvas_id": canvas_id},
                )
                assert list_for_hidden.status_code == 200, list_for_hidden.text
                assert all(item["id"] != full_export_id for item in list_for_hidden.json()["items"])
                assert full_hash not in list_for_hidden.text

                verify_a2 = client.post(f"{ANALYSIS}/exports/{full_export_id}/verify", headers=a2_headers)
                assert verify_a2.status_code == 200, verify_a2.text
                v2 = verify_a2.json()
                assert v2["verified"] is True
                assert v2["status"] == "verified"
                assert v2["hash_matched"] is True
                assert v2["row_count_matched"] is True
                assert v2["metrics_matched"] is True
                assert v2["expected_row_count"] == 2
                assert v2["recomputed_row_count"] == 2
                assert v2["expected_result_sha256"] == full_hash
                assert v2["recomputed_result_sha256"] == full_hash

                # 范围严格宽于原导出的复核人（王芳全区域复核原仅华东一城导出）应明确说明范围宽于基线而非误报源数据已变化
                verify_wider = client.post(f"{ANALYSIS}/exports/{east_export_id}/verify", headers=a2_headers)
                assert verify_wider.status_code == 200, verify_wider.text
                vw = verify_wider.json()
                assert vw["verified"] is False
                assert vw["status"] == "data_changed"
                assert "宽于导出基线" in vw["reason"]

                # 行范围更窄用户（张明，仅华东一城）调用 verify：返回 verified=False 且绝不泄露原导出行数或哈希
                verify_narrow = client.post(f"{ANALYSIS}/exports/{full_export_id}/verify", headers=narrow_headers)
                assert verify_narrow.status_code == 200, verify_narrow.text
                vn = verify_narrow.json()
                assert vn["verified"] is False
                assert vn["status"] == "scope_narrower"
                assert vn["hash_matched"] is False
                assert vn["expected_row_count"] is None
                assert vn["expected_result_sha256"] is None
                assert vn["recomputed_row_count"] == 1
                assert full_hash not in verify_narrow.text
                assert "华南二城" not in verify_narrow.text
                assert "90" not in vn["reason"]

                # 字段被隐藏用户（吴涛，隐藏 price）调用 verify：返回 verified=False 且不泄露原导出行数/哈希
                verify_hidden = client.post(f"{ANALYSIS}/exports/{full_export_id}/verify", headers=hidden_headers)
                assert verify_hidden.status_code == 200, verify_hidden.text
                vh = verify_hidden.json()
                assert vh["verified"] is False
                assert vh["status"] == "scope_narrower"
                assert vh["expected_row_count"] is None
                assert vh["expected_result_sha256"] is None
                assert full_hash not in verify_hidden.text

                # 6. 跨租户隔离：租户 B 管理员不可访问、下载或复核租户 A 的任何导出
                tb_list = client.get(f"{ANALYSIS}/exports", headers=tb_admin_headers)
                assert tb_list.status_code == 200
                assert all(item["id"] != full_export_id for item in tb_list.json()["items"])

                tb_dl = client.get(f"{ANALYSIS}/exports/{full_export_id}/download", headers=tb_admin_headers)
                assert tb_dl.status_code == 404
                assert tb_dl.json()["code"] == ErrorCode.NOT_FOUND.value

                tb_verify = client.post(f"{ANALYSIS}/exports/{full_export_id}/verify", headers=tb_admin_headers)
                assert tb_verify.status_code == 404
                assert tb_verify.json()["code"] == ErrorCode.NOT_FOUND.value

                # 7. 源数据发生变化后，第二位授权充分用户再次重算复核应标明 data_changed（verified=False）
                ext_engine2 = create_engine(make_url(platform_admin_url).set(database=biz_db), poolclass=NullPool)
                try:
                    with ext_engine2.begin() as conn:
                        conn.exec_driver_sql(
                            "INSERT INTO market_price_survey (collect_id, city, store, price) "
                            "VALUES ('R5', '华北三城', '丁', 50.0)"
                        )
                finally:
                    ext_engine2.dispose()

                verify_after_change = client.post(f"{ANALYSIS}/exports/{full_export_id}/verify", headers=a2_headers)
                assert verify_after_change.status_code == 200, verify_after_change.text
                vc = verify_after_change.json()
                assert vc["verified"] is False
                assert vc["status"] == "data_changed"
                assert vc["hash_matched"] is False
                assert vc["expected_row_count"] == 2
                assert vc["recomputed_row_count"] == 3
        finally:
            asyncio.run(cleanup_golden_sample(sample))


def test_legacy_object_grant_export_forbidden_and_org_match_scope_narrowing(
    platform_admin_url: str,
) -> None:
    """高风险安全回归：
    1. 未迁移为五级显式策略的旧对象授权数据集（内置部门视图与外部表）仅凭读授权一律拒绝导出（403）；
    2. 曾有显式 export 策略生成的导出，一旦清空策略回退至旧对象授权态，下载前复核立即 403 拒绝并写审计；
    3. 含 Q56 部门匹配的画布导出，组织范围更窄同行在列表不可见，复核返回 scope_narrower 且不泄哈希。
    """
    ext_db_name = f"ext_p110_sec_{uuid4().hex[:8]}"
    with (
        temporary_platform_database(platform_admin_url) as (_, url),
        _temporary_external_pg_db(
            platform_admin_url,
            db_name=ext_db_name,
            init_sql=[
                (
                    "CREATE TABLE legacy_market_tbl ("
                    "collect_id TEXT NOT NULL, "
                    "scope_dept_id TEXT NOT NULL, "
                    "biz_dept_id TEXT NOT NULL, "
                    "amount NUMERIC(10, 2) NOT NULL)"
                )
            ],
        ) as (biz_host, biz_port, biz_db, biz_user, biz_pass),
    ):
        sample = asyncio.run(build_golden_sample(url))
        tenant_a = sample.tenants["A"]
        tenant_a_db_url = make_url(url).set(database=tenant_a.database_name).render_as_string(hide_password=False)
        settings = _make_settings(url, secrets.token_hex(32), generate_encryption_key())

        dept_s1 = tenant_a.departments["sales_1"]
        dept_s2 = tenant_a.departments["sales_2"]

        ext_engine = create_engine(make_url(platform_admin_url).set(database=biz_db), poolclass=NullPool)
        try:
            with ext_engine.begin() as conn:
                conn.exec_driver_sql(
                    "INSERT INTO legacy_market_tbl (collect_id, scope_dept_id, biz_dept_id, amount) VALUES "
                    f"('C1', '{dept_s1}', '{dept_s1}', 100.0), "
                    f"('C2', '{dept_s2}', '{dept_s2}', 200.0)"
                )
        finally:
            ext_engine.dispose()

        mgr_acc = sample.accounts["李华"]
        mgr_emp_id = mgr_acc.employee_ids_by_tenant["A"]
        peer_acc = sample.accounts["张明"]
        peer_emp_id = peer_acc.employee_ids_by_tenant["A"]

        # 管理者在两个销售部门域同时拥有分析权限与部门读权
        for dept_id in (dept_s1, dept_s2):
            _grant_tenant_role(
                tenant_a_db_url,
                employee_id=mgr_emp_id,
                department_id=dept_id,
                permission_codes=[
                    DATA_SOURCE_MANAGE,
                    ORG_DEPARTMENT_READ,
                    ANALYSIS_DATASET_READ,
                    ANALYSIS_DATASET_MANAGE,
                    ANALYSIS_CANVAS_READ,
                    ANALYSIS_CANVAS_MANAGE,
                    ANALYSIS_CANVAS_EXECUTE,
                ],
            )
        # 同行张明仅在 sales_1 部门域拥有分析与部门读权（缺少 sales_2 部门读权）
        _grant_tenant_role(
            tenant_a_db_url,
            employee_id=peer_emp_id,
            department_id=dept_s1,
            permission_codes=[
                ORG_DEPARTMENT_READ,
                ANALYSIS_DATASET_READ,
                ANALYSIS_CANVAS_READ,
                ANALYSIS_CANVAS_MANAGE,
                ANALYSIS_CANVAS_EXECUTE,
            ],
        )

        app = create_app(settings=settings)
        try:
            with TestClient(app, base_url="https://testserver") as client:
                mgr_headers = _auth(_login_tenant(client, username=mgr_acc.username, tenant_id=tenant_a.tenant_id))
                peer_headers = _auth(_login_tenant(client, username=peer_acc.username, tenant_id=tenant_a.tenant_id))

                # 1a. 未配置五级显式策略的独立内置部门视图数据集（旧对象授权分支）：禁止导出
                dept_ds = client.post(
                    f"{ANALYSIS}/datasets",
                    headers=mgr_headers,
                    json={"name": "旧对象授权部门视图", "definition": {"kind": "departments"}},
                )
                assert dept_ds.status_code == 200, dept_ds.text
                dept_ds_id = dept_ds.json()["id"]

                dept_canvas = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=mgr_headers,
                    json={
                        "name": "旧部门视图导出反例",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "src",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": dept_ds_id},
                                }
                            ],
                            "edges": [],
                        },
                    },
                )
                assert dept_canvas.status_code == 200, dept_canvas.text
                dept_export_denied = client.post(
                    f"{ANALYSIS}/canvases/{dept_canvas.json()['id']}/exports",
                    headers=mgr_headers,
                    json={"version": 1, "node_id": "src", "port": "output", "export_format": "csv"},
                )
                assert dept_export_denied.status_code == 403, dept_export_denied.text
                assert dept_export_denied.json()["code"] == ErrorCode.PERMISSION_DENIED.value
                assert dept_export_denied.json()["detail"]["reason"] == "legacy_grant_export_forbidden"

                # 1b. 未配置五级显式策略的独立外部表数据集（仅靠对象读授权）：禁止导出
                ds_src = client.post(
                    "/api/v1/tenant/data-sources",
                    headers=mgr_headers,
                    json={
                        "code": "p110_legacy_ext",
                        "name": "旧授权外部库",
                        "db_kind": "postgresql",
                        "host": biz_host,
                        "port": biz_port,
                        "database_name": biz_db,
                        "schema_name": "public",
                        "username": biz_user,
                        "password": biz_pass,
                        "ssl_mode": "disable",
                        "allowed_tables": ["legacy_market_tbl"],
                    },
                )
                assert ds_src.status_code == 201, ds_src.text
                source_id = ds_src.json()["id"]

                ext_ds = client.post(
                    f"{ANALYSIS}/datasets",
                    headers=mgr_headers,
                    json={
                        "name": "旧对象授权外表",
                        "definition": {
                            "kind": "external",
                            "external": {
                                "source_id": source_id,
                                "table": "legacy_market_tbl",
                                "person_related": False,
                                "department_id_column": "scope_dept_id",
                                "columns": {
                                    "collect_id": "dimension",
                                    "biz_dept_id": "dimension",
                                    "amount": "measure",
                                },
                            },
                        },
                    },
                )
                assert ext_ds.status_code == 200, ext_ds.text
                ext_ds_id = ext_ds.json()["id"]

                ext_canvas = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=mgr_headers,
                    json={
                        "name": "外表导出反例画布",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "src",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": ext_ds_id},
                                }
                            ],
                            "edges": [],
                        },
                    },
                )
                assert ext_canvas.status_code == 200, ext_canvas.text
                ext_canvas_id = ext_canvas.json()["id"]

                legacy_ext_denied = client.post(
                    f"{ANALYSIS}/canvases/{ext_canvas_id}/exports",
                    headers=mgr_headers,
                    json={"version": 1, "node_id": "src", "port": "output", "export_format": "xlsx"},
                )
                assert legacy_ext_denied.status_code == 403, legacy_ext_denied.text
                assert legacy_ext_denied.json()["detail"]["reason"] == "legacy_grant_export_forbidden"

                # 2. 授予显式 export 策略后生成导出，随后清空策略回退至旧对象授权：下载立即 403 并记审计
                def _put_ext_policies(policies: list[dict[str, object]]) -> None:
                    ver = client.get(f"{ANALYSIS}/datasets/{ext_ds_id}/policies", headers=mgr_headers).json()["version"]
                    r = client.put(
                        f"{ANALYSIS}/datasets/{ext_ds_id}/policies",
                        headers=mgr_headers,
                        json={"version": ver, "policies": policies},
                    )
                    assert r.status_code == 200, r.text

                _put_ext_policies(
                    [
                        {
                            "project_id": None,
                            "grantee_type": "employee",
                            "grantee_id": str(mgr_emp_id),
                            "effect": "allow",
                            "row_scope_mode": "all_rows",
                            "row_scope_config": {},
                            "field_policies": {},
                            "allowed_operations": ["read", "run", "combine", "export"],
                            "model_access_level": "summary",
                        },
                        {
                            "project_id": None,
                            "grantee_type": "employee",
                            "grantee_id": str(peer_emp_id),
                            "effect": "allow",
                            "row_scope_mode": "all_rows",
                            "row_scope_config": {},
                            "field_policies": {},
                            "allowed_operations": ["read", "run", "combine"],
                            "model_access_level": "summary",
                        },
                    ]
                )
                created_ok = client.post(
                    f"{ANALYSIS}/canvases/{ext_canvas_id}/exports",
                    headers=mgr_headers,
                    json={"version": 1, "node_id": "src", "port": "output", "export_format": "csv"},
                )
                assert created_ok.status_code == 200, created_ok.text
                exp_id_to_revoke = created_ok.json()["id"]

                # 清空策略后，已迁移数据集默认全拒（no_matching_policy）；
                # 再模拟存量未迁移记录回退旧对象授权态，下载同样 403（legacy_grant_export_forbidden）并记审计
                _put_ext_policies([])
                dl_after_clear = client.get(f"{ANALYSIS}/exports/{exp_id_to_revoke}/download", headers=mgr_headers)
                assert dl_after_clear.status_code == 403, dl_after_clear.text
                assert dl_after_clear.json()["code"] == ErrorCode.PERMISSION_DENIED.value
                assert dl_after_clear.json()["detail"]["reason"] == "no_matching_policy"

                eng = create_engine(tenant_a_db_url, poolclass=NullPool)
                try:
                    with eng.begin() as conn:
                        conn.execute(
                            sa.text(
                                "UPDATE analysis_datasets SET scope_migration_status = 'not_applicable' "
                                "WHERE id = :ds_id"
                            ),
                            {"ds_id": str(UUID(ext_ds_id))},
                        )
                finally:
                    eng.dispose()

                dl_after_legacy = client.get(f"{ANALYSIS}/exports/{exp_id_to_revoke}/download", headers=mgr_headers)
                assert dl_after_legacy.status_code == 403, dl_after_legacy.text
                assert dl_after_legacy.json()["code"] == ErrorCode.PERMISSION_DENIED.value
                assert dl_after_legacy.json()["detail"]["reason"] == "legacy_grant_export_forbidden"

                eng = create_engine(tenant_a_db_url, poolclass=NullPool)
                try:
                    with eng.connect() as conn:
                        reasons = {
                            r[0]
                            for r in conn.execute(
                                sa.select(TenantAuditEvent.denied_reason).where(
                                    TenantAuditEvent.action == TenantAuditAction.ANALYSIS_EXPORT_DOWNLOAD.value,
                                    TenantAuditEvent.outcome == "denied",
                                    TenantAuditEvent.target_id == str(UUID(exp_id_to_revoke)),
                                )
                            ).all()
                        }
                        assert {"no_matching_policy", "legacy_grant_export_forbidden"} <= reasons
                finally:
                    eng.dispose()

                # 3. Q56 部门匹配范围收窄防泄露：
                # 恢复双方对外部表的全行授权，但同行张明缺少 sales_2 部门读权，
                # 列表应隐藏该导出，复核返回 scope_narrower 且不泄哈希
                _put_ext_policies(
                    [
                        {
                            "project_id": None,
                            "grantee_type": "employee",
                            "grantee_id": str(mgr_emp_id),
                            "effect": "allow",
                            "row_scope_mode": "all_rows",
                            "row_scope_config": {},
                            "field_policies": {},
                            "allowed_operations": ["read", "run", "combine", "export"],
                            "model_access_level": "summary",
                        },
                        {
                            "project_id": None,
                            "grantee_type": "employee",
                            "grantee_id": str(peer_emp_id),
                            "effect": "allow",
                            "row_scope_mode": "all_rows",
                            "row_scope_config": {},
                            "field_policies": {},
                            "allowed_operations": ["read", "run", "combine"],
                            "model_access_level": "summary",
                        },
                    ]
                )
                org_canvas = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=mgr_headers,
                    json={
                        "name": "Q56 部门匹配导出复核画布",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "src",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": ext_ds_id},
                                },
                                {
                                    "id": "om",
                                    "type": "org_match",
                                    "config_version": 1,
                                    "config": {
                                        "mode": "department",
                                        "left_key": "biz_dept_id",
                                        "department_match_by": "id",
                                        "on_conflict": "reject",
                                        "output_prefix": "matched",
                                    },
                                },
                            ],
                            "edges": [
                                {
                                    "id": "e1",
                                    "source": "src",
                                    "source_port": "output",
                                    "target": "om",
                                    "target_port": "main",
                                    "ordinal": 0,
                                }
                            ],
                        },
                    },
                )
                assert org_canvas.status_code == 200, org_canvas.text
                org_canvas_id = org_canvas.json()["id"]
                grant_org = client.put(
                    f"{ANALYSIS}/internal-shares/canvas/{org_canvas_id}",
                    headers=mgr_headers,
                    json={
                        "expected_version": 1,
                        "items": [
                            {
                                "grantee_type": "employee",
                                "grantee_id": str(peer_emp_id),
                                "can_view": True,
                                "can_interact": True,
                                "can_run": True,
                                "can_edit": False,
                                "can_export": True,
                                "can_reshare": False,
                            }
                        ],
                    },
                )
                assert grant_org.status_code == 200, grant_org.text

                org_exp = client.post(
                    f"{ANALYSIS}/canvases/{org_canvas_id}/exports",
                    headers=mgr_headers,
                    json={
                        "version": grant_org.json()["asset_version"],
                        "node_id": "om",
                        "port": "output",
                        "export_format": "csv",
                    },
                )
                assert org_exp.status_code == 200, org_exp.text
                org_exp_id = org_exp.json()["id"]
                org_exp_hash = org_exp.json()["result_sha256"]

                peer_list = client.get(
                    f"{ANALYSIS}/exports",
                    headers=peer_headers,
                    params={"canvas_id": org_canvas_id},
                )
                assert peer_list.status_code == 200, peer_list.text
                assert all(item["id"] != org_exp_id for item in peer_list.json()["items"])
                assert org_exp_hash not in peer_list.text

                peer_verify = client.post(f"{ANALYSIS}/exports/{org_exp_id}/verify", headers=peer_headers)
                assert peer_verify.status_code == 200, peer_verify.text
                pv = peer_verify.json()
                assert pv["verified"] is False
                assert pv["status"] == "scope_narrower"
                assert pv["expected_row_count"] is None
                assert pv["expected_result_sha256"] is None
                assert org_exp_hash not in peer_verify.text
        finally:
            asyncio.run(cleanup_golden_sample(sample))
