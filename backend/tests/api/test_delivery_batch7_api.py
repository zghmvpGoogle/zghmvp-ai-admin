"""第 7 批交付（#419：BL-022 / BL-024 / BL-025 / BL-026 / BL-027 / BL-044）真实 PostgreSQL API 集成回归。"""

from __future__ import annotations

import asyncio
import base64
import secrets
from uuid import UUID, uuid4

import polars as pl
import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.pool import NullPool

from app.auth.permissions import (
    ANALYSIS_CANVAS_EXECUTE,
    ANALYSIS_CANVAS_MANAGE,
    ANALYSIS_CANVAS_READ,
    ANALYSIS_DATASET_MANAGE,
    ANALYSIS_DATASET_READ,
    DATA_SOURCE_MANAGE,
)
from app.core.secret_box import SecretBox, generate_encryption_key
from app.core.settings import Settings
from app.db.tenant.analysis import AnalysisDataset, AnalysisFileBatch
from app.db.tenant.files import FileStatus, StoredFile
from app.engine.analytics.formula import SUPPORTED_FORMULA_FUNCTION_NAMES
from app.engine.analytics.isolation import IsolationError
from app.main import create_app
from app.modules.analysis import excel as analysis_excel
from app.modules.analysis import validation as analysis_validation
from tests.api.test_analysis_chat import ANALYSIS
from tests.api.test_analysis_projects_and_policies_api import _grant_tenant_role
from tests.api.test_data_sources import _auth, _login_tenant, _make_settings, _temporary_external_pg_db
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import build_golden_sample, cleanup_golden_sample


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def test_bl044_schema_only_deptless_external_auto_batch_label_and_corrupted_canvas_isolation(
    platform_admin_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """BL-044：无部门外联 validate_only 仅取 schema_only、缺省批次名防冲突自增、损坏数据集不拖垮正常画布列表。"""
    ext_db_name = f"ext_b7_{uuid4().hex[:8]}"
    with (
        temporary_platform_database(platform_admin_url) as (_, url),
        _temporary_external_pg_db(
            platform_admin_url,
            db_name=ext_db_name,
            init_sql=[
                ("CREATE TABLE market_b7 (city TEXT NOT NULL, brand TEXT NOT NULL, price NUMERIC(10, 2) NOT NULL)")
            ],
        ) as (biz_host, biz_port, biz_db, biz_user, biz_pass),
    ):
        sample = asyncio.run(build_golden_sample(url))
        tenant_a = sample.tenants["A"]
        tenant_a_db_url = make_url(url).set(database=tenant_a.database_name).render_as_string(hide_password=False)
        settings = _make_settings(url, secrets.token_hex(32), generate_encryption_key())

        mgr_acc = sample.accounts["李华"]
        mgr_emp_id = mgr_acc.employee_ids_by_tenant["A"]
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

        # 监听 extract_analysis_columns 的 schema_only 传参，确认建集校验零全表读取
        seen_schema_only: list[bool] = []
        orig_extract = analysis_validation.extract_analysis_columns

        async def _spy_extract(
            session: AsyncSession,
            *,
            tenant_id: UUID,
            source_id: UUID,
            secret_box: SecretBox,
            settings: Settings,
            table: str,
            columns: list[str],
            timeout: int,
            max_rows: int,
            schema_only: bool = False,
        ) -> pl.DataFrame:
            seen_schema_only.append(bool(schema_only))
            return await orig_extract(
                session,
                tenant_id=tenant_id,
                source_id=source_id,
                secret_box=secret_box,
                settings=settings,
                table=table,
                columns=columns,
                timeout=timeout,
                max_rows=max_rows,
                schema_only=schema_only,
            )

        monkeypatch.setattr(analysis_validation, "extract_analysis_columns", _spy_extract)

        t_engine = create_engine(tenant_a_db_url, poolclass=NullPool)
        app = create_app(settings=settings)
        try:
            with TestClient(app, base_url="https://testserver") as client:
                mgr_headers = _auth(_login_tenant(client, username=mgr_acc.username, tenant_id=tenant_a.tenant_id))

                ds_resp = client.post(
                    "/api/v1/tenant/data-sources",
                    headers=mgr_headers,
                    json={
                        "code": "market_b7_src",
                        "name": "第7批无部门外部库",
                        "db_kind": "postgresql",
                        "host": biz_host,
                        "port": biz_port,
                        "database_name": biz_db,
                        "schema_name": "public",
                        "username": biz_user,
                        "password": biz_pass,
                        "ssl_mode": "disable",
                        "allowed_tables": ["market_b7"],
                    },
                )
                assert ds_resp.status_code == 201, ds_resp.text
                source_id = ds_resp.json()["id"]

                # 1a. 非数值列错误声明为 measure 仍在 schema_only 下被精准拦截
                bad_measure = client.post(
                    f"{ANALYSIS}/datasets",
                    headers=mgr_headers,
                    json={
                        "name": "错误度量类型表",
                        "definition": {
                            "kind": "external",
                            "external": {
                                "source_id": source_id,
                                "table": "market_b7",
                                "person_related": False,
                                "columns": {"city": "measure", "price": "measure"},
                            },
                        },
                    },
                )
                assert bad_measure.status_code == 422, bad_measure.text
                assert seen_schema_only
                assert seen_schema_only[-1] is True

                # 1b. 合法无部门外联建集同样仅用 schema_only=True
                seen_schema_only.clear()
                ext_ds_resp = client.post(
                    f"{ANALYSIS}/datasets",
                    headers=mgr_headers,
                    json={
                        "name": "无部门外联市场表",
                        "definition": {
                            "kind": "external",
                            "external": {
                                "source_id": source_id,
                                "table": "market_b7",
                                "person_related": False,
                                "columns": {"city": "dimension", "brand": "dimension", "price": "measure"},
                            },
                        },
                    },
                )
                assert ext_ds_resp.status_code == 200, ext_ds_resp.text
                assert seen_schema_only == [True]
                ext_ds_id = ext_ds_resp.json()["id"]
                ext_pol_resp = client.get(f"{ANALYSIS}/datasets/{ext_ds_id}/policies", headers=mgr_headers)
                assert ext_pol_resp.status_code == 200, ext_pol_resp.text
                ext_ds_ver = ext_pol_resp.json()["version"]

                # 为李华授予该无部门外联数据集的读取与运行权限，便于建画布后再测试损坏定义隔离
                grant_ext = client.put(
                    f"{ANALYSIS}/datasets/{ext_ds_id}/policies",
                    headers=mgr_headers,
                    json={
                        "version": ext_ds_ver,
                        "policies": [
                            {
                                "project_id": None,
                                "grantee_type": "employee",
                                "grantee_id": str(mgr_emp_id),
                                "effect": "allow",
                                "row_scope_mode": "all_rows",
                                "row_scope_config": {},
                                "field_policies": {},
                                "allowed_operations": ["read", "run", "edit"],
                                "model_access_level": "summary",
                            }
                        ],
                    },
                )
                assert grant_ext.status_code == 200, grant_ext.text

                # 2. 持久文件数据集：首批故意命名为“批次 2”，续传留空/None 自动跳过冲突升为“批次 3”、“批次 4”
                file_ds_resp = client.post(
                    f"{ANALYSIS}/datasets/file",
                    headers=mgr_headers,
                    json={
                        "name": "自增批次号文件集",
                        "original_filename": "b1.csv",
                        "batch_label": "批次 2",
                        "xlsx": _b64("城市,价格\n上海,10\n"),
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": [
                            {"index": 1, "name": "城市", "kind": "dimension"},
                            {"index": 2, "name": "价格", "kind": "measure"},
                        ],
                    },
                )
                assert file_ds_resp.status_code == 200, file_ds_resp.text
                file_ds_id = file_ds_resp.json()["id"]
                assert file_ds_resp.json()["batch_no"] == 1

                append_omit = client.post(
                    f"{ANALYSIS}/datasets/{file_ds_id}/batches",
                    headers=mgr_headers,
                    json={
                        "expected_version": 1,
                        "original_filename": "b2.csv",
                        "xlsx": _b64("城市,价格\n北京,20\n"),
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": [
                            {"index": 1, "name": "城市", "kind": "dimension"},
                            {"index": 2, "name": "价格", "kind": "measure"},
                        ],
                    },
                )
                assert append_omit.status_code == 200, append_omit.text
                assert append_omit.json()["batch_no"] == 2

                append_null = client.post(
                    f"{ANALYSIS}/datasets/{file_ds_id}/batches",
                    headers=mgr_headers,
                    json={
                        "expected_version": 2,
                        "batch_label": None,
                        "original_filename": "b3.csv",
                        "xlsx": _b64("城市,价格\n深圳,30\n"),
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": [
                            {"index": 1, "name": "城市", "kind": "dimension"},
                            {"index": 2, "name": "价格", "kind": "measure"},
                        ],
                    },
                )
                assert append_null.status_code == 200, append_null.text
                assert append_null.json()["batch_no"] == 3

                batches_resp = client.get(f"{ANALYSIS}/datasets/{file_ds_id}/batches", headers=mgr_headers)
                assert batches_resp.status_code == 200, batches_resp.text
                labels_by_no = {b["batch_no"]: b["batch_label"] for b in batches_resp.json()["items"]}
                assert labels_by_no == {1: "批次 2", 2: "批次 3", 3: "批次 4"}

                # 3. 画布 A 引用健康文件数据集，画布 B 引用外联数据集；随后故意破坏外联数据集 definition
                c_good = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=mgr_headers,
                    json={
                        "name": "健康画布A",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "src",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": file_ds_id},
                                }
                            ],
                            "edges": [],
                        },
                    },
                )
                assert c_good.status_code == 200, c_good.text
                good_canvas_id = c_good.json()["id"]

                c_bad = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=mgr_headers,
                    json={
                        "name": "损坏依赖画布B",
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
                assert c_bad.status_code == 200, c_bad.text
                bad_canvas_id = c_bad.json()["id"]

                # 直接在租户库写入损坏的 definition JSON
                with t_engine.begin() as conn:
                    conn.execute(
                        sa.update(AnalysisDataset)
                        .where(AnalysisDataset.id == ext_ds_id)
                        .values(definition={"kind": "external", "external": {}})
                    )

                listed = client.get(f"{ANALYSIS}/canvases", headers=mgr_headers)
                assert listed.status_code == 200, listed.text
                canvas_ids = {item["id"] for item in listed.json()["items"]}
                assert good_canvas_id in canvas_ids
                assert bad_canvas_id not in canvas_ids
        finally:
            t_engine.dispose()
            asyncio.run(cleanup_golden_sample(sample))


def test_bl022_bl024_bl025_bl026_bl027_end_to_end_api(
    platform_admin_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """BL-022/024/025/026/027：节点目录与公式函数库、手工表零落盘/持久化、新算子全链路执行与差异核查。"""
    with temporary_platform_database(platform_admin_url) as (_, url):
        sample = asyncio.run(build_golden_sample(url))
        tenant_a = sample.tenants["A"]
        tenant_a_db_url = make_url(url).set(database=tenant_a.database_name).render_as_string(hide_password=False)
        settings = _make_settings(url, secrets.token_hex(32), generate_encryption_key())
        t_engine = create_engine(tenant_a_db_url, poolclass=NullPool)
        app = create_app(settings=settings)
        try:
            with TestClient(app, base_url="https://testserver") as client:
                admin_headers = _auth(
                    _login_tenant(client, username=tenant_a.initial_admin_username, tenant_id=tenant_a.tenant_id)
                )

                # 1. BL-027：node-types 返回全部 38 个节点类型和 9 个公式函数目录元数据
                nt_resp = client.get(f"{ANALYSIS}/node-types", headers=admin_headers)
                assert nt_resp.status_code == 200, nt_resp.text
                nt_body = nt_resp.json()
                node_types_set = {item["type"] for item in nt_body["items"]}
                for expected_type in (
                    "drop_empty",
                    "split_merge_columns",
                    "cohort_retention",
                    "hypothesis_test",
                    "anova_test",
                    "weighted_stats",
                    "crosstab_analysis",
                ):
                    assert expected_type in node_types_set
                formula_funcs = nt_body["formula_functions"]
                assert {f["name"] for f in formula_funcs} == set(SUPPORTED_FORMULA_FUNCTION_NAMES)
                assert all(f["params"] and f["example"] and f["summary"] for f in formula_funcs)

                # 2. BL-022：页面手工建表/剪贴板粘贴序列化 CSV —— 零落盘临时预检 vs 持久化保存
                # 附带未选中的行号列确保第 2 行全空白业务记录原样进入数据集，供后续 drop_empty 与 node-diff 真实核验
                manual_csv = (
                    "行号,区域标签,门店名,销售额,留白列\n"
                    '1,"华东-上海","星光超市,旗舰店",120,\n'
                    '2,"   "," ", ,\n'
                    '3,"华东-杭州","明珠百货",95,\n'
                )
                inspect_resp = client.post(
                    f"{ANALYSIS}/excel/inspect",
                    headers=admin_headers,
                    json={
                        "run_id": str(uuid4()),
                        "node_id": "manual_temp",
                        "xlsx": _b64(manual_csv),
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": [
                            {"index": 2, "name": "区域标签", "kind": "dimension"},
                            {"index": 3, "name": "门店名", "kind": "dimension"},
                            {"index": 4, "name": "销售额", "kind": "measure"},
                            {"index": 5, "name": "留白列", "kind": "dimension"},
                        ],
                    },
                )
                assert inspect_resp.status_code == 200, inspect_resp.text
                assert inspect_resp.json()["ticket"]
                with t_engine.connect() as conn:
                    assert conn.execute(sa.select(sa.func.count(StoredFile.id))).scalar_one() == 0
                    assert conn.execute(sa.select(sa.func.count(AnalysisFileBatch.id))).scalar_one() == 0

                # 持久保存为可复用文件数据集（左表：含空白行、全空列、待拆分复合列）
                left_ds = client.post(
                    f"{ANALYSIS}/datasets/file",
                    headers=admin_headers,
                    json={
                        "name": "手工建表清洗与统计样本",
                        "original_filename": "manual_table.csv",
                        "batch_label": "手工录入 1",
                        "xlsx": _b64(manual_csv),
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": [
                            {"index": 2, "name": "区域标签", "kind": "dimension"},
                            {"index": 3, "name": "门店名", "kind": "dimension"},
                            {"index": 4, "name": "销售额", "kind": "measure"},
                            {"index": 5, "name": "留白列", "kind": "dimension"},
                        ],
                    },
                )
                assert left_ds.status_code == 200, left_ds.text
                left_ds_id = left_ds.json()["id"]
                with t_engine.connect() as conn:
                    assert (
                        conn.execute(
                            sa.select(sa.func.count(StoredFile.id)).where(StoredFile.status == FileStatus.BOUND.value)
                        ).scalar_one()
                        == 1
                    )

                # 右表：用于模糊关联（门店标准名映射）
                right_csv = "大区,标准门店,等级\n华东,星光超市旗舰店,S\n华东,明珠百货店,A\n"
                right_ds = client.post(
                    f"{ANALYSIS}/datasets/file",
                    headers=admin_headers,
                    json={
                        "name": "标准门店字典表",
                        "original_filename": "stores.csv",
                        "batch_label": "字典 1",
                        "xlsx": _b64(right_csv),
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": [
                            {"index": 1, "name": "大区", "kind": "dimension"},
                            {"index": 2, "name": "标准门店", "kind": "dimension"},
                            {"index": 3, "name": "等级", "kind": "dimension"},
                        ],
                    },
                )
                assert right_ds.status_code == 200, right_ds.text
                right_ds_id = right_ds.json()["id"]

                # 为左右两个持久文件集授予跨源组合权限（combine），供模糊关联节点使用
                with t_engine.connect() as conn:
                    from app.db.tenant.employees import Employee

                    admin_emp_id = conn.execute(
                        sa.select(Employee.id).where(Employee.account_id == tenant_a.initial_admin_account_id)
                    ).scalar_one()
                for ds_id_to_grant in (left_ds_id, right_ds_id):
                    pol_get = client.get(f"{ANALYSIS}/datasets/{ds_id_to_grant}/policies", headers=admin_headers)
                    assert pol_get.status_code == 200, pol_get.text
                    pol_put = client.put(
                        f"{ANALYSIS}/datasets/{ds_id_to_grant}/policies",
                        headers=admin_headers,
                        json={
                            "version": pol_get.json()["version"],
                            "policies": [
                                {
                                    "project_id": None,
                                    "grantee_type": "employee",
                                    "grantee_id": str(admin_emp_id),
                                    "effect": "allow",
                                    "row_scope_mode": "all_rows",
                                    "row_scope_config": {},
                                    "field_policies": {},
                                    "allowed_operations": ["read", "run", "edit", "combine"],
                                    "model_access_level": "summary",
                                }
                            ],
                        },
                    )
                    assert pol_put.status_code == 200, pol_put.text

                # 统计样本表：覆盖留存、假设检验、方差分析、加权统计、交叉表
                stat_rows = ["uid,event_date,grp,outcome,val,w"]
                for i in range(1, 13):
                    grp = "A" if i <= 6 else "B"
                    outcome = "成交" if i % 2 == 0 else "未成交"
                    val = 10 + i if grp == "A" else 30 + i
                    stat_rows.append(f"U{i},2026-01-01,{grp},{outcome},{val},{1.0 + (i % 3)}")
                    if i <= 8:
                        stat_rows.append(f"U{i},2026-02-01,{grp},{outcome},{val + 1},{1.0 + (i % 3)}")
                stat_ds = client.post(
                    f"{ANALYSIS}/datasets/file",
                    headers=admin_headers,
                    json={
                        "name": "高级统计样本集",
                        "original_filename": "stats.csv",
                        "batch_label": "统计 1",
                        "xlsx": _b64("\n".join(stat_rows) + "\n"),
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": [
                            {"index": 1, "name": "uid", "kind": "dimension"},
                            {"index": 2, "name": "event_date", "kind": "dimension"},
                            {"index": 3, "name": "grp", "kind": "dimension"},
                            {"index": 4, "name": "outcome", "kind": "dimension"},
                            {"index": 5, "name": "val", "kind": "measure"},
                            {"index": 6, "name": "w", "kind": "measure"},
                        ],
                    },
                )
                assert stat_ds.status_code == 200, stat_ds.text
                stat_ds_id = stat_ds.json()["id"]

                # 3. 在同一画布中端到端执行 BL-024 + BL-025 + BL-026 全部 7 个新算子 + 模糊关联
                plan_def = {
                    "schema_version": 2,
                    "nodes": [
                        {"id": "src_l", "type": "dataset", "config_version": 1, "config": {"dataset_id": left_ds_id}},
                        {"id": "src_r", "type": "dataset", "config_version": 1, "config": {"dataset_id": right_ds_id}},
                        {"id": "src_s", "type": "dataset", "config_version": 1, "config": {"dataset_id": stat_ds_id}},
                        {
                            "id": "n_drop",
                            "type": "drop_empty",
                            "config_version": 1,
                            "config": {
                                "scope": "both",
                                "treat_whitespace_as_empty": True,
                            },
                        },
                        {
                            "id": "n_split",
                            "type": "split_merge_columns",
                            "config_version": 1,
                            "config": {
                                "mode": "split",
                                "source_column": "区域标签",
                                "split_by": "delimiter",
                                "delimiter": "-",
                                "split_count": 2,
                                "output_names": "大区名,城市名",
                                "drop_source": True,
                            },
                        },
                        {
                            "id": "n_fuzzy",
                            "type": "join",
                            "config_version": 1,
                            "config": {
                                "left_key": "门店名",
                                "right_key": "标准门店",
                                "extra_keys": [{"left_key": "大区名", "right_key": "大区"}],
                                "how": "left",
                                "match_mode": "fuzzy",
                                "fuzzy_algorithm": "jaro_winkler",
                                "fuzzy_threshold": 0.75,
                                "confidence_column": "匹配置信度",
                            },
                        },
                        {
                            "id": "n_cast_dt",
                            "type": "convert_type",
                            "config_version": 1,
                            "config": {"column": "event_date", "target": "date", "date_format": "iso"},
                        },
                        {
                            "id": "n_cohort",
                            "type": "cohort_retention",
                            "config_version": 1,
                            "config": {
                                "entity_column": "uid",
                                "period_column": "event_date",
                                "granularity": "month",
                                "max_periods": 2,
                            },
                        },
                        {
                            "id": "n_htest",
                            "type": "hypothesis_test",
                            "config_version": 1,
                            "config": {
                                "test_kind": "welch_t",
                                "group_column": "grp",
                                "value_column": "val",
                                "group_a": "A",
                                "group_b": "B",
                            },
                        },
                        {
                            "id": "n_anova",
                            "type": "anova_test",
                            "config_version": 1,
                            "config": {"group_column": "grp", "value_column": "val"},
                        },
                        {
                            "id": "n_weighted",
                            "type": "weighted_stats",
                            "config_version": 1,
                            "config": {
                                "value_column": "val",
                                "weight_column": "w",
                                "group_by": ["grp"],
                            },
                        },
                        {
                            "id": "n_crosstab",
                            "type": "crosstab_analysis",
                            "config_version": 1,
                            "config": {
                                "row_column": "grp",
                                "col_column": "outcome",
                                "weight_column": "w",
                            },
                        },
                    ],
                    "edges": [
                        {
                            "id": "e1",
                            "source": "src_l",
                            "source_port": "output",
                            "target": "n_drop",
                            "target_port": "main",
                            "ordinal": 0,
                        },
                        {
                            "id": "e2",
                            "source": "n_drop",
                            "source_port": "output",
                            "target": "n_split",
                            "target_port": "main",
                            "ordinal": 0,
                        },
                        {
                            "id": "e3",
                            "source": "n_split",
                            "source_port": "output",
                            "target": "n_fuzzy",
                            "target_port": "left",
                            "ordinal": 0,
                        },
                        {
                            "id": "e4",
                            "source": "src_r",
                            "source_port": "output",
                            "target": "n_fuzzy",
                            "target_port": "right",
                            "ordinal": 0,
                        },
                        {
                            "id": "e5a",
                            "source": "src_s",
                            "source_port": "output",
                            "target": "n_cast_dt",
                            "target_port": "main",
                            "ordinal": 0,
                        },
                        {
                            "id": "e5b",
                            "source": "n_cast_dt",
                            "source_port": "output",
                            "target": "n_cohort",
                            "target_port": "main",
                            "ordinal": 0,
                        },
                        {
                            "id": "e6",
                            "source": "src_s",
                            "source_port": "output",
                            "target": "n_htest",
                            "target_port": "main",
                            "ordinal": 0,
                        },
                        {
                            "id": "e7",
                            "source": "src_s",
                            "source_port": "output",
                            "target": "n_anova",
                            "target_port": "main",
                            "ordinal": 0,
                        },
                        {
                            "id": "e8",
                            "source": "src_s",
                            "source_port": "output",
                            "target": "n_weighted",
                            "target_port": "main",
                            "ordinal": 0,
                        },
                        {
                            "id": "e9",
                            "source": "src_s",
                            "source_port": "output",
                            "target": "n_crosstab",
                            "target_port": "main",
                            "ordinal": 0,
                        },
                    ],
                }
                c_resp = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=admin_headers,
                    json={"name": "第7批全算子验证画布", "definition": plan_def},
                )
                assert c_resp.status_code == 200, c_resp.text
                c_id = c_resp.json()["id"]
                c_ver = c_resp.json()["version"]

                exec_resp = client.post(
                    f"{ANALYSIS}/canvases/{c_id}/execute",
                    headers=admin_headers,
                    json={"run_id": str(uuid4()), "version": c_ver},
                )
                assert exec_resp.status_code == 200, exec_resp.text
                nodes_by_id = {n["node_id"]: n for n in exec_resp.json()["nodes"]}

                # drop_empty 剔除空白行与“留白列”
                assert len(nodes_by_id["n_drop"]["rows"]) == 2
                assert "留白列" not in nodes_by_id["n_drop"]["columns"]
                drop_summary = nodes_by_id["n_drop"]["node_evidence"]["formula_or_metric_summary"]
                assert any("移除空行 1 行" in note and "移除空列 1 列" in note for note in drop_summary)

                # split_merge_columns 拆出大区名、城市名
                assert nodes_by_id["n_split"]["rows"][0]["大区名"] == "华东"
                assert nodes_by_id["n_split"]["rows"][0]["城市名"] == "上海"

                # fuzzy join 产出匹配置信度并关联标准等级
                fuzzy_rows = {r["城市名"]: r for r in nodes_by_id["n_fuzzy"]["rows"]}
                assert fuzzy_rows["上海"]["等级"] == "S"
                assert fuzzy_rows["上海"]["匹配置信度"] >= 0.75
                assert fuzzy_rows["杭州"]["等级"] == "A"

                # 五个高级统计节点均正常产出 rows / node_evidence / evaluation，且不泄露明细标识
                assert len(nodes_by_id["n_cohort"]["rows"]) == 2
                assert nodes_by_id["n_htest"]["rows"][0]["p_value"] < 0.001
                assert nodes_by_id["n_htest"]["evaluation"]["p_value"] < 0.001
                assert nodes_by_id["n_anova"]["rows"][0]["p_value"] < 0.001
                assert len(nodes_by_id["n_weighted"]["rows"]) == 2
                assert len(nodes_by_id["n_crosstab"]["rows"]) == 4
                for stat_id in ("n_cohort", "n_htest", "n_anova", "n_weighted", "n_crosstab"):
                    ev_summary = " ".join(nodes_by_id[stat_id]["node_evidence"]["formula_or_metric_summary"])
                    assert "U1" not in ev_summary
                    assert "U1" not in str(nodes_by_id[stat_id]["evaluation"])

                # 4. BL-024 node-diff 核查 drop_empty 被删空行
                diff_resp = client.post(
                    f"{ANALYSIS}/canvases/inspect-node-diff",
                    headers=admin_headers,
                    json={
                        "canvas_id": c_id,
                        "version": c_ver,
                        "candidate": False,
                        "node_id": "n_drop",
                        "port": "output",
                        "category": "removed",
                        "page": 1,
                        "page_size": 20,
                    },
                )
                assert diff_resp.status_code == 200, diff_resp.text
                diff_body = diff_resp.json()
                assert diff_body["supported"] is True
                assert diff_body["counts"]["removed"] == 1
                assert len(diff_body["rows"]) == 1

                # 5. BL-044 隔离错误文案统一（直接触发 excel.py 的 IsolationError 映射，校验稳定错误码与统一中文提示）
                class _BrokenJob:
                    def __init__(self, limits: object) -> None:
                        self.limits = limits

                    def __enter__(self) -> object:
                        raise IsolationError("mock_sandbox_unavailable")

                    def __exit__(self, *_exc: object) -> None:
                        return None

                    def cancel(self) -> None:
                        return None

                monkeypatch.setattr(analysis_excel, "Job", _BrokenJob)
                iso_resp = client.post(
                    f"{ANALYSIS}/excel/inspect",
                    headers=admin_headers,
                    json={
                        "run_id": str(uuid4()),
                        "node_id": "manual_iso",
                        "xlsx": _b64("a,b\n1,2\n"),
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": [
                            {"index": 1, "name": "a", "kind": "dimension"},
                            {"index": 2, "name": "b", "kind": "measure"},
                        ],
                    },
                )
                assert iso_resp.status_code == 503
                assert iso_resp.json()["code"] == "ANALYSIS_ISOLATION"
                assert iso_resp.json()["message"] == "无法建立工作簿解析隔离，请联系管理员检查运行环境"
        finally:
            t_engine.dispose()
            asyncio.run(cleanup_golden_sample(sample))
