"""无部门 PostgreSQL 市场表与显式持久化文件数据集全链路回归测试（P1-05 / #312）。"""

import asyncio
import base64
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
    DATA_SOURCE_MANAGE,
)
from app.core.secret_box import generate_encryption_key
from app.db.tenant.analysis import AnalysisFileBatch
from app.db.tenant.employees import Employee
from app.db.tenant.files import FileStatus, StoredFile, TenantStorageUsage
from app.main import create_app
from tests.api.test_analysis_chat import ANALYSIS
from tests.api.test_analysis_projects_and_policies_api import _grant_tenant_role
from tests.api.test_data_sources import _auth, _login_tenant, _make_settings, _temporary_external_pg_db
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import build_golden_sample, cleanup_golden_sample


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def test_departmentless_external_market_table_with_field_metadata_and_policies(
    platform_admin_url: str,
) -> None:
    """无部门列 PG 市场表建集（无需 org:department:read）、字段元数据分离、未授权拒绝与区域限行执行。"""
    ext_db_name = f"ext_p105_{uuid4().hex[:8]}"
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
                    "brand TEXT NOT NULL, "
                    "store TEXT NOT NULL, "
                    "price NUMERIC(10, 2) NOT NULL)"
                )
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
                    "INSERT INTO market_price_survey (collect_id, city, brand, store, price) VALUES "
                    "('R1', '华东一城', '星辰', '甲', 10.0), "
                    "('R2', '华东一城', '星辰', '甲', 20.0), "
                    "('R3', '华东一城', '星辰', '乙', 30.0), "
                    "('R9', '华南二城', '星辰', '丙', 90.0)"
                )
        finally:
            ext_engine.dispose()

        # 李华拥有数据源和数据集管理权，但故意不授 org:department:read，验证无部门列市场表可独立建集
        mgr_acc = sample.accounts["李华"]
        mgr_emp_id = mgr_acc.employee_ids_by_tenant["A"]
        analyst_acc = sample.accounts["赵磊"]
        analyst_emp_id = analyst_acc.employee_ids_by_tenant["A"]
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

        app = create_app(settings=settings)
        try:
            with TestClient(app, base_url="https://testserver") as client:
                mgr_headers = _auth(_login_tenant(client, username=mgr_acc.username, tenant_id=tenant_a.tenant_id))
                analyst_headers = _auth(
                    _login_tenant(client, username=analyst_acc.username, tenant_id=tenant_a.tenant_id)
                )

                ds_resp = client.post(
                    "/api/v1/tenant/data-sources",
                    headers=mgr_headers,
                    json={
                        "code": "market_deptless",
                        "name": "无部门市场报价库",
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
                assert ds_resp.status_code == 201, ds_resp.text
                source_id = ds_resp.json()["id"]

                # 1. 无 department_id_column / employee_no_column 建集，并分离物理列与显示名/稳定标识
                created = client.post(
                    f"{ANALYSIS}/datasets",
                    headers=mgr_headers,
                    json={
                        "name": "独立市场报价表",
                        "definition": {
                            "kind": "external",
                            "external": {
                                "source_id": source_id,
                                "table": "market_price_survey",
                                "person_related": False,
                                "columns": {
                                    "collect_id": "dimension",
                                    "city": "dimension",
                                    "brand": "dimension",
                                    "store": "dimension",
                                    "price": "measure",
                                },
                                "field_metadata": {
                                    "price": {"field_id": "unit_price", "label": "单价（元）", "role": "measure"},
                                    "store": {"field_id": "store_name", "label": "采集门店", "role": "dimension"},
                                },
                            },
                        },
                    },
                )
                assert created.status_code == 200, created.text
                dataset_id = created.json()["id"]

                # 2. 尚未授予任何五级策略前：范围未知一律拒绝（普通目录不可见、建画布 403）
                normal_list = client.get(f"{ANALYSIS}/datasets", headers=mgr_headers)
                assert normal_list.status_code == 200
                assert all(item["id"] != dataset_id for item in normal_list.json()["items"])

                # 管理视图（manage_view=true）允许管理员看到待授策略的数据集元数据
                manage_list = client.get(
                    f"{ANALYSIS}/datasets",
                    headers=mgr_headers,
                    params={"manage_view": "true"},
                )
                assert manage_list.status_code == 200
                managed_item = next(i for i in manage_list.json()["items"] if i["id"] == dataset_id)
                assert managed_item["has_department_mapping"] is False
                assert managed_item["field_metadata"]["price"]["label"] == "单价（元）"
                assert managed_item["field_metadata"]["price"]["field_id"] == "unit_price"

                # 无部门列的市场表拒绝使用 department_domain 策略（422）
                pol_ver = client.get(f"{ANALYSIS}/datasets/{dataset_id}/policies", headers=mgr_headers).json()[
                    "version"
                ]
                bad_dept_pol = client.put(
                    f"{ANALYSIS}/datasets/{dataset_id}/policies",
                    headers=mgr_headers,
                    json={
                        "version": pol_ver,
                        "policies": [
                            {
                                "project_id": None,
                                "grantee_type": "employee",
                                "grantee_id": str(analyst_emp_id),
                                "effect": "allow",
                                "row_scope_mode": "department_domain",
                                "row_scope_config": {},
                                "field_policies": {},
                                "allowed_operations": ["read", "run"],
                                "model_access_level": "summary",
                            }
                        ],
                    },
                )
                assert bad_dept_pol.status_code == 422

                # 3. 授予区域限行（city = 华东一城），无部门读权的分析师可建画布并精确算出 3 条 / 合计 60 / 均价 20
                ok_pol = client.put(
                    f"{ANALYSIS}/datasets/{dataset_id}/policies",
                    headers=mgr_headers,
                    json={
                        "version": pol_ver,
                        "policies": [
                            {
                                "project_id": None,
                                "grantee_type": "employee",
                                "grantee_id": str(analyst_emp_id),
                                "effect": "allow",
                                "row_scope_mode": "business_key",
                                "row_scope_config": {"column": "city", "values": ["华东一城"]},
                                "field_policies": {},
                                "allowed_operations": ["read", "run"],
                                "model_access_level": "summary",
                            }
                        ],
                    },
                )
                assert ok_pol.status_code == 200, ok_pol.text

                canvas = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=analyst_headers,
                    json={
                        "name": "无部门市场表均价分析",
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
                assert canvas.status_code == 200, canvas.text
                run_resp = client.post(
                    f"{ANALYSIS}/canvases/{canvas.json()['id']}/execute",
                    headers=analyst_headers,
                    json={"run_id": str(uuid4()), "version": canvas.json()["version"]},
                )
                assert run_resp.status_code == 200, run_resp.text
                agg_node = next(n for n in run_resp.json()["nodes"] if n["node_id"] == "agg")
                assert agg_node["rows"] == [
                    {"city": "华东一城", "cnt": 3, "total_price": pytest.approx(60.0), "avg_price": pytest.approx(20.0)}
                ]
        finally:
            asyncio.run(cleanup_golden_sample(sample))


def test_persistent_file_dataset_batches_versions_conflicts_and_zero_disk_temp_isolation(
    platform_admin_url: str,
) -> None:
    """临时零落盘隔离、显式持久化文件数据集、配额计量、批次追加（列顺序颠倒）、冲突提示、版本失效与释放留存。"""
    with temporary_platform_database(platform_admin_url) as (_, url):
        sample = asyncio.run(build_golden_sample(url))
        tenant_a = sample.tenants["A"]
        tenant_b = sample.tenants["B"]
        tenant_a_db_url = make_url(url).set(database=tenant_a.database_name).render_as_string(hide_password=False)
        settings = _make_settings(url, secrets.token_hex(32), generate_encryption_key())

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

        # 批次 A 与批次 B（列顺序故意完全颠倒，含跨区域记录丙店用于区域策略验证）
        batch_a_csv = "采集编号,城市,门店,价格\nR1,华东一城,甲,10\nR2,华东一城,甲,20\n"
        batch_b_reversed_csv = "价格,门店,城市,采集编号\n10,甲,华东一城,R1\n30,乙,华东一城,R3\n90,丙,华南二城,R9\n"
        bad_schema_csv = "采集编号,城市,错误列\nR4,华东一城,15\n"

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
                admin_b = _auth(
                    _login_tenant(client, username=tenant_b.initial_admin_username, tenant_id=tenant_b.tenant_id)
                )

                # 1. 临时文件预检（ADR 0022 零落盘）：绝不写入 stored_files 或 analysis_file_batches
                temp_resp = client.post(
                    f"{ANALYSIS}/excel/inspect",
                    headers=admin_a,
                    json={
                        "run_id": str(uuid4()),
                        "node_id": "temp_excel",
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
                assert temp_resp.status_code == 200, temp_resp.text
                with t_engine.connect() as conn:
                    assert conn.execute(sa.select(sa.func.count(StoredFile.id))).scalar_one() == 0
                    assert conn.execute(sa.select(sa.func.count(AnalysisFileBatch.id))).scalar_one() == 0

                # 2. 禁止通过普通 /datasets 接口伪造 kind=file 数据集
                forged = client.post(
                    f"{ANALYSIS}/datasets",
                    headers=admin_a,
                    json={
                        "name": "伪造文件集",
                        "definition": {"kind": "file", "file": {"columns": {"价格": "measure"}}},
                    },
                )
                assert forged.status_code == 422

                # 3. 损坏/危险文件在隔离解析子进程即被拒绝，零落盘且不扣配额
                bad_file = client.post(
                    f"{ANALYSIS}/datasets/file",
                    headers=admin_a,
                    json={
                        "name": "损坏文件集",
                        "original_filename": "bad.xlsx",
                        "batch_label": "坏批",
                        "xlsx": base64.b64encode(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1not_allowed_ole2").decode(),
                        "sheet": "Sheet1",
                        "file_format": "xlsx",
                        "selected_columns": [{"index": 1, "name": "价格", "kind": "measure"}],
                    },
                )
                assert bad_file.status_code == 422
                with t_engine.connect() as conn:
                    assert conn.execute(sa.select(sa.func.count(StoredFile.id))).scalar_one() == 0

                # 4. 用户显式保存为可复用持久文件数据集（A 批，v1）
                created = client.post(
                    f"{ANALYSIS}/datasets/file",
                    headers=admin_a,
                    json={
                        "name": "门店采集持久文件集",
                        "original_filename": "batch_a.csv",
                        "batch_label": "A批",
                        "xlsx": _b64(batch_a_csv),
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": [
                            {"index": 1, "name": "采集编号", "kind": "dimension", "label": "采集唯一编号"},
                            {"index": 2, "name": "城市", "kind": "dimension"},
                            {"index": 3, "name": "门店", "kind": "dimension"},
                            {"index": 4, "name": "价格", "kind": "measure", "label": "单价（元）"},
                        ],
                    },
                )
                assert created.status_code == 200, created.text
                body = created.json()
                ds_id = body["id"]
                batch1_id = body["batch_id"]
                assert body["version"] == 1
                assert body["input_version"] == 1
                assert body["row_count"] == 2
                assert body["total_rows"] == 2

                # 校验租户存储落盘与配额计量
                with t_engine.connect() as conn:
                    sf_rows = (
                        conn.execute(sa.select(StoredFile.status, StoredFile.bound_object_type, StoredFile.size_bytes))
                        .mappings()
                        .all()
                    )
                    assert len(sf_rows) == 1
                    assert sf_rows[0]["status"] == FileStatus.BOUND.value
                    assert sf_rows[0]["bound_object_type"] == "analysis_file_batch"
                    usage = (
                        conn.execute(sa.select(TenantStorageUsage.file_count, TenantStorageUsage.used_bytes))
                        .mappings()
                        .one()
                    )
                    assert usage["file_count"] == 1
                    assert usage["used_bytes"] == sf_rows[0]["size_bytes"] > 0
                    admin_emp_id = conn.execute(
                        sa.select(Employee.id).where(Employee.account_id == tenant_a.initial_admin_account_id)
                    ).scalar_one()

                # 默认仅创建者本人可见，另一成员绝不可自动读取（禁止默认全租户可读）
                assert all(
                    i["id"] != ds_id
                    for i in client.get(f"{ANALYSIS}/datasets", headers=analyst_headers).json()["items"]
                )
                # 跨租户隔离：租户 B 管理员看不到该文件集批次
                assert client.get(f"{ANALYSIS}/datasets/{ds_id}/batches", headers=admin_b).status_code == 404

                # 保存草稿绑定 v1，供后续验证追加批次后触发草稿版本冲突提示
                draft_v1 = client.put(
                    f"{ANALYSIS}/draft",
                    headers=admin_a,
                    json={
                        "dataset_versions": {ds_id: 1},
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "src",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": ds_id},
                                }
                            ],
                            "edges": [],
                        },
                    },
                )
                assert draft_v1.status_code == 200, draft_v1.text

                # 5. 冲突提示验证：结构不匹配（422）、重复内容（409）、同名批次（409）、版本过期（409）
                mismatch = client.post(
                    f"{ANALYSIS}/datasets/{ds_id}/batches",
                    headers=admin_a,
                    json={
                        "expected_version": 1,
                        "original_filename": "bad_schema.csv",
                        "batch_label": "错误结构批",
                        "xlsx": _b64(bad_schema_csv),
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": [
                            {"index": 1, "name": "采集编号", "kind": "dimension"},
                            {"index": 2, "name": "城市", "kind": "dimension"},
                            {"index": 3, "name": "错误列", "kind": "measure"},
                        ],
                    },
                )
                assert mismatch.status_code == 422
                assert mismatch.json()["detail"]["conflict_kind"] == "schema_mismatch"

                dup_content = client.post(
                    f"{ANALYSIS}/datasets/{ds_id}/batches",
                    headers=admin_a,
                    json={
                        "expected_version": 1,
                        "original_filename": "dup.csv",
                        "batch_label": "疑似重复批",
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
                assert dup_content.status_code == 409
                assert dup_content.json()["detail"]["conflict_kind"] == "duplicate_batch_content"

                dup_label = client.post(
                    f"{ANALYSIS}/datasets/{ds_id}/batches",
                    headers=admin_a,
                    json={
                        "expected_version": 1,
                        "original_filename": "b_rev.csv",
                        "batch_label": "A批",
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
                assert dup_label.status_code == 409
                assert dup_label.json()["detail"]["conflict_kind"] == "duplicate_batch_label"

                stale_ver = client.post(
                    f"{ANALYSIS}/datasets/{ds_id}/batches",
                    headers=admin_a,
                    json={
                        "expected_version": 99,
                        "original_filename": "b_rev.csv",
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
                assert stale_ver.status_code == 409

                # 6. 合法追加列顺序颠倒的 B 批：自动对齐列顺序，版本号与输入版本同步升至 2
                appended = client.post(
                    f"{ANALYSIS}/datasets/{ds_id}/batches",
                    headers=admin_a,
                    json={
                        "expected_version": 1,
                        "original_filename": "batch_b_reversed.csv",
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
                b2_body = appended.json()
                batch2_id = b2_body["batch_id"]
                assert b2_body["version"] == 2
                assert b2_body["input_version"] == 2
                assert b2_body["batch_no"] == 2
                assert b2_body["total_rows"] == 5

                # 既有草稿立刻感知输入版本变更（conflict=True）
                draft_check = client.get(f"{ANALYSIS}/draft", headers=admin_a)
                assert draft_check.status_code == 200
                assert draft_check.json()["conflict"] is True

                # 7. 给赵磊授予华东一城业务键范围，在画布中按采集编号去重并执行双口径均价（20.0 vs 22.5）
                set_pol = client.put(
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
                                "allowed_operations": ["read", "run", "edit"],
                                "model_access_level": "summary",
                            },
                            {
                                "project_id": None,
                                "grantee_type": "employee",
                                "grantee_id": str(analyst_emp_id),
                                "effect": "allow",
                                "row_scope_mode": "business_key",
                                "row_scope_config": {"column": "城市", "values": ["华东一城"]},
                                "field_policies": {},
                                "allowed_operations": ["read", "run"],
                                "model_access_level": "summary",
                            },
                        ],
                    },
                )
                assert set_pol.status_code == 200, set_pol.text
                # set_pol 将数据集版本推进到 3

                canvas = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=analyst_headers,
                    json={
                        "name": "持久文件双批次金标准画布",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "src",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": ds_id},
                                },
                                {
                                    "id": "dedup",
                                    "type": "deduplicate",
                                    "config_version": 1,
                                    "config": {"keys": ["采集编号"], "order_by": "价格", "descending": False},
                                },
                                {
                                    "id": "rec_agg",
                                    "type": "aggregate",
                                    "config_version": 1,
                                    "config": {
                                        "groups": [],
                                        "measures": [
                                            {"op": "count", "column": None, "alias": "cnt"},
                                            {"op": "sum", "column": "价格", "alias": "total_price"},
                                            {"op": "avg", "column": "价格", "alias": "record_avg"},
                                        ],
                                    },
                                },
                                {
                                    "id": "by_store",
                                    "type": "aggregate",
                                    "config_version": 1,
                                    "config": {
                                        "groups": ["门店"],
                                        "measures": [{"op": "avg", "column": "价格", "alias": "store_avg"}],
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
                            ],
                            "edges": [
                                {
                                    "id": "e1",
                                    "source": "src",
                                    "source_port": "output",
                                    "target": "dedup",
                                    "target_port": "main",
                                    "ordinal": 0,
                                },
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
                            ],
                        },
                    },
                )
                assert canvas.status_code == 200, canvas.text
                c_id = canvas.json()["id"]
                c_ver = canvas.json()["version"]
                run_res = client.post(
                    f"{ANALYSIS}/canvases/{c_id}/execute",
                    headers=analyst_headers,
                    json={"run_id": str(uuid4()), "version": c_ver},
                )
                assert run_res.status_code == 200, run_res.text
                nodes_by_id = {n["node_id"]: n for n in run_res.json()["nodes"]}
                assert nodes_by_id["rec_agg"]["rows"] == [
                    {"cnt": 3, "total_price": pytest.approx(60.0), "record_avg": pytest.approx(20.0)}
                ]
                assert nodes_by_id["eq_agg"]["rows"] == [{"equal_weight_avg": pytest.approx(22.5)}]

                # 8. 删除第 2 批（释放其 stored_file），阻止删空最后 1 批；删画布再删数据集释放全部存储文件
                del_b2 = client.delete(
                    f"{ANALYSIS}/datasets/{ds_id}/batches/{batch2_id}",
                    headers=admin_a,
                    params={"version": 3},
                )
                assert del_b2.status_code == 200, del_b2.text
                assert del_b2.json()["version"] == 4
                assert del_b2.json()["input_version"] == 3
                assert del_b2.json()["total_rows"] == 2

                # 不可删空最后一个活跃批次
                del_last = client.delete(
                    f"{ANALYSIS}/datasets/{ds_id}/batches/{batch1_id}",
                    headers=admin_a,
                    params={"version": 4},
                )
                assert del_last.status_code == 422

                # 解除画布引用后删除持久文件数据集，校验全部 stored_files 均已进入 deleted + purge_after 留存队列
                assert (
                    client.delete(
                        f"{ANALYSIS}/canvases/{c_id}",
                        headers=analyst_headers,
                        params={"version": c_ver},
                    ).status_code
                    == 200
                )
                assert (
                    client.delete(
                        f"{ANALYSIS}/datasets/{ds_id}",
                        headers=admin_a,
                        params={"version": 4},
                    ).status_code
                    == 200
                )
                with t_engine.connect() as conn:
                    sf_after = conn.execute(sa.select(StoredFile.status, StoredFile.purge_after)).mappings().all()
                    assert len(sf_after) == 2
                    assert all(
                        s["status"] == FileStatus.DELETED.value and s["purge_after"] is not None for s in sf_after
                    )
        finally:
            t_engine.dispose()
            asyncio.run(cleanup_golden_sample(sample))


def test_manage_view_does_not_leak_private_project_datasets_to_non_member(
    platform_admin_url: str,
) -> None:
    """PR #323 阻塞回归：持有 analysis:dataset:manage 的非项目成员不可经 manage_view=true 枚举私有项目数据集。"""
    ext_db_name = f"ext_p105_priv_{uuid4().hex[:8]}"
    with (
        temporary_platform_database(platform_admin_url) as (_, url),
        _temporary_external_pg_db(
            platform_admin_url,
            db_name=ext_db_name,
            init_sql=["CREATE TABLE priv_market (sku TEXT NOT NULL, price NUMERIC(10, 2) NOT NULL)"],
        ) as (biz_host, biz_port, biz_db, biz_user, biz_pass),
    ):
        sample = asyncio.run(build_golden_sample(url))
        tenant_a = sample.tenants["A"]
        tenant_a_db_url = make_url(url).set(database=tenant_a.database_name).render_as_string(hide_password=False)
        settings = _make_settings(url, secrets.token_hex(32), generate_encryption_key())

        owner_acc = sample.accounts["李华"]
        other_mgr_acc = sample.accounts["赵磊"]
        for acc, dept_key in ((owner_acc, "sales_1"), (other_mgr_acc, "sales_2")):
            _grant_tenant_role(
                tenant_a_db_url,
                employee_id=acc.employee_ids_by_tenant["A"],
                department_id=tenant_a.departments[dept_key],
                permission_codes=[
                    DATA_SOURCE_MANAGE,
                    ANALYSIS_DATASET_READ,
                    ANALYSIS_DATASET_MANAGE,
                    ANALYSIS_CANVAS_READ,
                    ANALYSIS_CANVAS_MANAGE,
                ],
            )

        app = create_app(settings=settings)
        try:
            with TestClient(app, base_url="https://testserver") as client:
                owner_h = _auth(_login_tenant(client, username=owner_acc.username, tenant_id=tenant_a.tenant_id))
                other_h = _auth(_login_tenant(client, username=other_mgr_acc.username, tenant_id=tenant_a.tenant_id))

                # 1. 李华创建私有项目 P1（仅李华本人为成员）
                proj_resp = client.post(
                    f"{ANALYSIS}/projects",
                    headers=owner_h,
                    json={"name": "绝密市场调研项目", "description": "仅项目成员可见"},
                )
                assert proj_resp.status_code == 200, proj_resp.text
                project_id = proj_resp.json()["id"]

                # 2. 在 P1 内创建外部表数据集与持久文件数据集
                src_resp = client.post(
                    "/api/v1/tenant/data-sources",
                    headers=owner_h,
                    json={
                        "code": "priv_market_src",
                        "name": "私有市场库",
                        "db_kind": "postgresql",
                        "host": biz_host,
                        "port": biz_port,
                        "database_name": biz_db,
                        "schema_name": "public",
                        "username": biz_user,
                        "password": biz_pass,
                        "ssl_mode": "disable",
                        "allowed_tables": ["priv_market"],
                    },
                )
                assert src_resp.status_code == 201, src_resp.text
                source_id = src_resp.json()["id"]

                ext_ds = client.post(
                    f"{ANALYSIS}/datasets",
                    headers=owner_h,
                    json={
                        "name": "绝密外部报价表",
                        "project_id": project_id,
                        "definition": {
                            "kind": "external",
                            "external": {
                                "source_id": source_id,
                                "table": "priv_market",
                                "person_related": False,
                                "columns": {"sku": "dimension", "price": "measure"},
                            },
                        },
                    },
                )
                assert ext_ds.status_code == 200, ext_ds.text
                ext_ds_id = ext_ds.json()["id"]

                csv_text = "sku,price\nA1,18.5\n"
                file_ds = client.post(
                    f"{ANALYSIS}/datasets/file",
                    headers=owner_h,
                    json={
                        "name": "绝密文件报价集",
                        "project_id": project_id,
                        "original_filename": "secret.csv",
                        "batch_label": "首批",
                        "xlsx": _b64(csv_text),
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": [
                            {"index": 1, "name": "sku", "kind": "dimension"},
                            {"index": 2, "name": "price", "kind": "measure"},
                        ],
                    },
                )
                assert file_ds.status_code == 200, file_ds.text
                file_ds_id = file_ds.json()["id"]

                # 3. 非项目成员赵磊（虽持有 analysis:dataset:manage + data_source:manage）不可枚举 P1 内数据集
                other_list = client.get(
                    f"{ANALYSIS}/datasets",
                    headers=other_h,
                    params={"manage_view": "true"},
                )
                assert other_list.status_code == 200, other_list.text
                other_ids = {item["id"] for item in other_list.json()["items"]}
                assert ext_ds_id not in other_ids
                assert file_ds_id not in other_ids

                other_proj_list = client.get(
                    f"{ANALYSIS}/datasets",
                    headers=other_h,
                    params={"manage_view": "true", "project_id": project_id},
                )
                assert other_proj_list.status_code == 404

                other_batches = client.get(f"{ANALYSIS}/datasets/{file_ds_id}/batches", headers=other_h)
                assert other_batches.status_code == 404

                # 4. 项目成员李华在管理视图下可正常看到两个数据集
                owner_list = client.get(
                    f"{ANALYSIS}/datasets",
                    headers=owner_h,
                    params={"manage_view": "true", "project_id": project_id},
                )
                assert owner_list.status_code == 200, owner_list.text
                owner_ids = {item["id"] for item in owner_list.json()["items"]}
                assert {ext_ds_id, file_ds_id} <= owner_ids
        finally:
            asyncio.run(cleanup_golden_sample(sample))
