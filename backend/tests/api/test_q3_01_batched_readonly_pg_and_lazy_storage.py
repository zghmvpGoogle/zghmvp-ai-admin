"""Q3-01（#386）真实 PG18 服务端游标分批流式落盘与持久文件/派生数据集惰性读取集成测试。"""

from __future__ import annotations

import asyncio
import base64
import secrets
from fractions import Fraction
from pathlib import Path
from uuid import UUID, uuid4

import polars as pl
import psycopg
import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

from app.auth.guard import build_cli_tenant_context, get_clock
from app.auth.permissions import (
    ANALYSIS_CANVAS_EXECUTE,
    ANALYSIS_CANVAS_MANAGE,
    ANALYSIS_CANVAS_READ,
    ANALYSIS_DATASET_MANAGE,
    ANALYSIS_DATASET_READ,
    DATA_SOURCE_MANAGE,
)
from app.core.config_store import bind_config_store
from app.core.errors import AppError, ErrorCode
from app.core.secret_box import SecretBox, generate_encryption_key
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.tenant.analysis import AnalysisDataset, AnalysisDatasetPolicy, AnalysisFileBatch
from app.db.tenant.files import StoredFile
from app.engine.analytics.nodes import (
    AggregateConfig,
    AggregateNode,
    DatasetConfig,
    DatasetNode,
    Measure,
)
from app.engine.analytics.out_of_core import (
    OutOfCoreConfig,
    OutOfCoreWorkspace,
    StagedSource,
    execute_out_of_core_plan,
)
from app.engine.analytics.plan import Edge, Plan
from app.engine.analytics.processing import DeduplicateConfig, DeduplicateNode
from app.engine.analytics.readonly_pg import (
    DuckDBSourceError,
    PgTableExtractSpec,
    extract_table_to_parquet_from_readonly_pg,
)
from app.engine.analytics.sandbox import Limits
from app.main import create_app
from app.modules.analysis.derived_storage import (
    resolve_derived_dataset_parquet_source,
    scan_derived_dataset_lazy,
)
from app.modules.analysis.file_datasets_service import (
    resolve_file_dataset_parquet_sources,
    scan_file_dataset_lazy,
)
from app.modules.analysis.schemas import DatasetDefinition
from app.modules.data_sources.connector import BusinessPgTarget, open_verified_readonly_pg_connection
from app.modules.data_sources.service import extract_analysis_columns_to_parquet
from app.modules.files.storage import StorageNamespace, resolve_storage_path
from app.tenancy import TenantEnginePool, open_tenant_session
from tests.api.test_analysis_chat import ANALYSIS
from tests.api.test_analysis_projects_and_policies_api import _grant_tenant_role
from tests.api.test_data_sources import _auth, _login_tenant, _make_settings, _temporary_external_pg_db
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import build_golden_sample, cleanup_golden_sample


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def test_batched_readonly_pg_server_cursor_streams_to_parquet_and_feeds_out_of_core(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """外部只读 PG 服务端游标跨多批流式落盘 Parquet，覆盖 0 行表、多 OID 类型、超限零残留，并直连外存引擎核对真值。"""
    ext_db_name = f"ext_q301_{uuid4().hex[:8]}"
    with _temporary_external_pg_db(
        platform_admin_url,
        db_name=ext_db_name,
        init_sql=[
            (
                "CREATE TABLE market_quotes ("
                "collect_id TEXT NOT NULL, "
                "batch_seq BIGINT NOT NULL, "
                "brand TEXT NOT NULL, "
                "store_id TEXT NOT NULL, "
                "price NUMERIC(12, 2), "
                "observed_on DATE, "
                "is_promo BOOLEAN)"
            ),
            "CREATE TABLE empty_quotes (collect_id TEXT NOT NULL, price NUMERIC(12, 2))",
        ],
    ) as (biz_host, biz_port, biz_db, biz_user, biz_pass):
        # 写入 250 条合成市场报价（125 唯一采集编号 * 2 批次，batch_seq=2 覆盖 batch_seq=1）
        ext_engine = create_engine(make_url(platform_admin_url).set(database=biz_db), poolclass=NullPool)
        expected_by_brand: dict[str, list[Fraction]] = {}
        try:
            with ext_engine.begin() as conn:
                rows_sql: list[str] = []
                for cid in range(125):
                    brand = f"B{cid % 5}"
                    store = f"S{cid % 10}"
                    p1 = 999
                    p2 = 10 + (cid % 25)
                    expected_by_brand.setdefault(brand, []).append(Fraction(p2))
                    rows_sql.append(f"('C{cid}', 1, '{brand}', '{store}', {p1}.00, DATE '2026-01-01', FALSE)")
                    rows_sql.append(f"('C{cid}', 2, '{brand}', '{store}', {p2}.00, DATE '2026-01-02', TRUE)")
                conn.exec_driver_sql(
                    "INSERT INTO market_quotes "
                    "(collect_id, batch_seq, brand, store_id, price, observed_on, is_promo) VALUES "
                    + ", ".join(rows_sql)
                )
        finally:
            ext_engine.dispose()

        target = BusinessPgTarget(
            host=biz_host,
            port=biz_port,
            database_name=biz_db,
            schema_name="public",
            username=biz_user,
            password=biz_pass,
            ssl_mode="disable",
        )

        with OutOfCoreWorkspace(OutOfCoreConfig(memory_mb=64, threads=2, max_temp_mb=256), base_dir=tmp_path) as ws:
            out_dir = ws.allocate_input_dir("pg_quotes")
            empty_dir = ws.allocate_input_dir("pg_empty")
            cap_dir = ws.allocate_input_dir("pg_cap")
            cancel_dir = ws.allocate_input_dir("pg_cancel")

            with open_verified_readonly_pg_connection(
                target,
                platform_database_name="postgres",
                statement_timeout_ms=15_000,
            ) as (pg_conn, _ver):
                # 1. batch_rows=37 强制跨越 7 个服务端游标批次流式落盘 Parquet
                streamed = extract_table_to_parquet_from_readonly_pg(
                    pg_conn,
                    schema_name="public",
                    allowed_tables=["market_quotes", "empty_quotes"],
                    spec=PgTableExtractSpec(
                        table_name="market_quotes",
                        columns=["collect_id", "batch_seq", "brand", "store_id", "price", "observed_on", "is_promo"],
                    ),
                    output_dir=out_dir,
                    max_rows=1000,
                    batch_rows=37,
                )
                assert streamed.row_count == 250
                assert streamed.batch_count == 7
                assert len(streamed.parquet_paths) == 7
                assert streamed.schema["price"] == pl.Float64
                assert streamed.schema["observed_on"] == pl.Date
                assert streamed.schema["is_promo"] == pl.Boolean

                # 2. 0 行表必须写入带完整列类型的空 Parquet 文件
                empty_res = extract_table_to_parquet_from_readonly_pg(
                    pg_conn,
                    schema_name="public",
                    allowed_tables=["market_quotes", "empty_quotes"],
                    spec=PgTableExtractSpec(table_name="empty_quotes", columns=["collect_id", "price"]),
                    output_dir=empty_dir,
                    max_rows=1000,
                    batch_rows=37,
                )
                assert empty_res.row_count == 0
                assert len(empty_res.parquet_paths) == 1
                assert pl.scan_parquet(empty_res.parquet_paths[0]).collect_schema() == pl.Schema(
                    {"collect_id": pl.String, "price": pl.Float64}
                )

                # 3. 超过 max_rows 必须立即失败并零残留清空已写批次文件
                with pytest.raises(DuckDBSourceError, match="上限"):
                    extract_table_to_parquet_from_readonly_pg(
                        pg_conn,
                        schema_name="public",
                        allowed_tables=["market_quotes"],
                        spec=PgTableExtractSpec(table_name="market_quotes", columns=["collect_id", "price"]),
                        output_dir=cap_dir,
                        max_rows=80,
                        batch_rows=30,
                    )
                assert list(cap_dir.iterdir()) == [], "超行数上限中止后必须清空已落盘批次文件"

                # 4. 中途取消回调必须立即停止拉取并零残留清空已写批次文件
                seen_batches = 0

                def _abort_on_second_batch() -> None:
                    nonlocal seen_batches
                    seen_batches += 1
                    if seen_batches >= 2:
                        raise InterruptedError("cancelled_mid_stream")

                with pytest.raises(InterruptedError, match="cancelled_mid_stream"):
                    extract_table_to_parquet_from_readonly_pg(
                        pg_conn,
                        schema_name="public",
                        allowed_tables=["market_quotes"],
                        spec=PgTableExtractSpec(table_name="market_quotes", columns=["collect_id", "price"]),
                        output_dir=cancel_dir,
                        max_rows=1000,
                        batch_rows=30,
                        check_cancelled=_abort_on_second_batch,
                    )
                assert list(cancel_dir.iterdir()) == [], "取消中止后必须清空已落盘批次文件"

            # 5. 将分批落盘的 7 个 Parquet 直接送入受控外存引擎执行去重+聚合，并比对独立 Fraction 真值
            ds_id = uuid4()
            staged = StagedSource(
                source_id=ds_id,
                name="market_quotes",
                format="parquet",
                paths=streamed.parquet_paths,
                schema=streamed.schema,
                measures=frozenset({"batch_seq", "price"}),
                dimensions=("collect_id", "brand", "store_id", "observed_on", "is_promo"),
                scope_kind="business_scope",
                department_domain=uuid4(),
                department_identity=None,
                authorized_departments=frozenset({"scope:pg"}),
            )
            plan = Plan(
                schema_version=2,
                nodes=[
                    DatasetNode(type="dataset", id="src", config_version=1, config=DatasetConfig(dataset_id=ds_id)),
                    DeduplicateNode(
                        type="deduplicate",
                        id="dedup",
                        config_version=1,
                        config=DeduplicateConfig(keys=["collect_id"], order_by="batch_seq", descending=True),
                    ),
                    AggregateNode(
                        type="aggregate",
                        id="agg",
                        config_version=1,
                        config=AggregateConfig(
                            groups=["brand"],
                            measures=[
                                Measure(op="count", column=None, alias="cnt"),
                                Measure(op="avg", column="price", alias="avg_price"),
                            ],
                        ),
                    ),
                ],
                edges=[
                    Edge(id="e1", source="src", source_port="output", target="dedup", target_port="main", ordinal=0),
                    Edge(id="e2", source="dedup", source_port="output", target="agg", target_port="main", ordinal=0),
                ],
            )
            lim = Limits(
                threshold=5,
                memory_mb=64,
                threads=2,
                timeout_seconds=30.0,
                max_rows=1000,
                source_max_rows=10_000,
            )
            ooc_df = (
                execute_out_of_core_plan(plan, {ds_id: staged}, ws, limits=lim)
                .outputs[("agg", "output")]
                .frame.sort("brand")
            )

            for brand, vals in sorted(expected_by_brand.items()):
                expected_avg = sum(vals) / len(vals)
                row = ooc_df.filter(pl.col("brand") == brand).to_dicts()[0]
                assert row["cnt"] == len(vals) == 25
                assert abs(row["avg_price"] - float(expected_avg)) < 1e-12


def test_batched_readonly_pg_anti_example_rejects_writable_internal_db_sentinel_and_non_allowlist(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """反例 1：分批游标路径必须严格拦截可写连接、保留内部库名、内部库注释、内部哨兵表与非白名单表。"""
    admin_url = make_url(platform_admin_url)

    # 1. 可写连接（未启用只读事务模式）必须被拒绝
    ext_db_name = f"ext_q301_rochk_{uuid4().hex[:8]}"
    with _temporary_external_pg_db(
        platform_admin_url,
        db_name=ext_db_name,
        init_sql=["CREATE TABLE allowed_tbl (id BIGINT, val NUMERIC(10,2))", "CREATE TABLE secret_tbl (id BIGINT)"],
    ) as (biz_host, biz_port, biz_db, biz_user, biz_pass):
        writable_conn = psycopg.connect(
            host=biz_host,
            port=biz_port,
            dbname=biz_db,
            user=biz_user,
            password=biz_pass,
            sslmode="disable",
            autocommit=True,
        )
        try:
            with pytest.raises(DuckDBSourceError, match="只读事务模式"):
                extract_table_to_parquet_from_readonly_pg(
                    writable_conn,
                    schema_name="public",
                    allowed_tables=["allowed_tbl"],
                    spec=PgTableExtractSpec(table_name="allowed_tbl", columns=["id", "val"]),
                    output_dir=tmp_path,
                    max_rows=100,
                )
        finally:
            writable_conn.close()

        # 2. 非白名单表在只读连接上同样必须被拒绝
        ro_conn = psycopg.connect(
            host=biz_host,
            port=biz_port,
            dbname=biz_db,
            user=biz_user,
            password=biz_pass,
            sslmode="disable",
            options="-c default_transaction_read_only=on -c statement_timeout=5000",
            autocommit=True,
        )
        try:
            with pytest.raises(DuckDBSourceError, match="白名单"):
                extract_table_to_parquet_from_readonly_pg(
                    ro_conn,
                    schema_name="public",
                    allowed_tables=["allowed_tbl"],
                    spec=PgTableExtractSpec(table_name="secret_tbl", columns=["id"]),
                    output_dir=tmp_path,
                    max_rows=100,
                )
        finally:
            ro_conn.close()

    # 3. 保留内部库名（tenant_*）必须被拒绝
    tenant_like_db = f"tenant_q301_{uuid4().hex[:8]}"
    with _temporary_external_pg_db(
        platform_admin_url,
        db_name=tenant_like_db,
        init_sql=["CREATE TABLE biz (id BIGINT)"],
    ) as (h, p, dbn, usr, pwd):
        ro_conn = psycopg.connect(
            host=h,
            port=p,
            dbname=dbn,
            user=usr,
            password=pwd,
            sslmode="disable",
            options="-c default_transaction_read_only=on -c statement_timeout=5000",
            autocommit=True,
        )
        try:
            with pytest.raises(DuckDBSourceError, match="内部租户库或恢复库"):
                extract_table_to_parquet_from_readonly_pg(
                    ro_conn,
                    schema_name="public",
                    allowed_tables=["biz"],
                    spec=PgTableExtractSpec(table_name="biz", columns=["id"]),
                    output_dir=tmp_path,
                    max_rows=100,
                )
        finally:
            ro_conn.close()

    # 4. 内部库注释（zghmvp-tenant:）必须被拒绝
    comment_db = f"ext_q301_cmt_{uuid4().hex[:8]}"
    with _temporary_external_pg_db(
        platform_admin_url,
        db_name=comment_db,
        comment="zghmvp-tenant:fake",
        init_sql=["CREATE TABLE biz (id BIGINT)"],
    ) as (h, p, dbn, usr, pwd):
        ro_conn = psycopg.connect(
            host=h,
            port=p,
            dbname=dbn,
            user=usr,
            password=pwd,
            sslmode="disable",
            options="-c default_transaction_read_only=on -c statement_timeout=5000",
            autocommit=True,
        )
        try:
            with pytest.raises(DuckDBSourceError, match="系统内部标记"):
                extract_table_to_parquet_from_readonly_pg(
                    ro_conn,
                    schema_name="public",
                    allowed_tables=["biz"],
                    spec=PgTableExtractSpec(table_name="biz", columns=["id"]),
                    output_dir=tmp_path,
                    max_rows=100,
                )
        finally:
            ro_conn.close()

    # 5. 内部哨兵表（platform_accounts / tenant_meta）必须被拒绝
    sentinel_db = f"ext_q301_snt_{uuid4().hex[:8]}"
    with _temporary_external_pg_db(
        platform_admin_url,
        db_name=sentinel_db,
        init_sql=["CREATE TABLE platform_accounts (id BIGINT)", "CREATE TABLE biz (id BIGINT)"],
    ) as (h, p, dbn, usr, pwd):
        ro_conn = psycopg.connect(
            host=h,
            port=p,
            dbname=dbn,
            user=usr,
            password=pwd,
            sslmode="disable",
            options="-c default_transaction_read_only=on -c statement_timeout=5000",
            autocommit=True,
        )
        try:
            with pytest.raises(DuckDBSourceError, match="系统内部表"):
                extract_table_to_parquet_from_readonly_pg(
                    ro_conn,
                    schema_name="public",
                    allowed_tables=["biz"],
                    spec=PgTableExtractSpec(table_name="biz", columns=["id"]),
                    output_dir=tmp_path,
                    max_rows=100,
                )
        finally:
            ro_conn.close()

    assert admin_url.host is not None


def test_lazy_file_dataset_derived_snapshot_and_data_source_parquet_service(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """持久文件数据集多批次与派生快照支持流式 SHA-256 校验+惰性扫描，篡改或撤权 Fail-Fast，数据源服务支持分批落盘。"""
    ext_db_name = f"ext_q301_svc_{uuid4().hex[:8]}"
    with (
        temporary_platform_database(platform_admin_url) as (_, url),
        _temporary_external_pg_db(
            platform_admin_url,
            db_name=ext_db_name,
            init_sql=["CREATE TABLE sales_raw (sku TEXT NOT NULL, amount NUMERIC(10,2) NOT NULL)"],
        ) as (biz_host, biz_port, biz_db, biz_user, biz_pass),
    ):
        sample = asyncio.run(build_golden_sample(url))
        tenant_a = sample.tenants["A"]
        tenant_a_db_url = make_url(url).set(database=tenant_a.database_name).render_as_string(hide_password=False)
        enc_key = generate_encryption_key()
        settings = _make_settings(url, secrets.token_hex(32), enc_key)

        ext_engine = create_engine(make_url(platform_admin_url).set(database=biz_db), poolclass=NullPool)
        try:
            with ext_engine.begin() as conn:
                conn.exec_driver_sql(
                    "INSERT INTO sales_raw (sku, amount) VALUES "
                    + ", ".join(f"('SKU_{i}', {(i % 10) + 1}.00)" for i in range(60))
                )
        finally:
            ext_engine.dispose()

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

        app = create_app(settings=settings)
        try:
            with TestClient(app, base_url="https://testserver") as client:
                headers = _auth(_login_tenant(client, username=mgr_acc.username, tenant_id=tenant_a.tenant_id))

                # 1. 创建数据源，验证服务层 extract_analysis_columns_to_parquet
                ds_resp = client.post(
                    "/api/v1/tenant/data-sources",
                    headers=headers,
                    json={
                        "code": "q301_pg",
                        "name": "Q3-01 外部只读库",
                        "db_kind": "postgresql",
                        "host": biz_host,
                        "port": biz_port,
                        "database_name": biz_db,
                        "schema_name": "public",
                        "username": biz_user,
                        "password": biz_pass,
                        "ssl_mode": "disable",
                        "allowed_tables": ["sales_raw"],
                    },
                )
                assert ds_resp.status_code == 201, ds_resp.text
                source_id = UUID(ds_resp.json()["id"])

                # 2. 创建持久化文件数据集（两批 CSV 落盘为两个租户隔离 Parquet 批次）
                csv_b1 = "collect_id,brand,store,price\nR1,星辰,甲,10\nR2,星辰,甲,20\n"
                csv_b2 = "collect_id,brand,store,price\nR3,星辰,乙,30\n"
                create_file_resp = client.post(
                    f"{ANALYSIS}/datasets/file",
                    headers=headers,
                    json={
                        "name": "市场报价持久集",
                        "batch_label": "第一批",
                        "original_filename": "batch1.csv",
                        "xlsx": _b64(csv_b1),
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": [
                            {"index": 1, "name": "collect_id", "kind": "dimension"},
                            {"index": 2, "name": "brand", "kind": "dimension"},
                            {"index": 3, "name": "store", "kind": "dimension"},
                            {"index": 4, "name": "price", "kind": "measure"},
                        ],
                    },
                )
                assert create_file_resp.status_code == 200, create_file_resp.text
                file_ds_id = UUID(create_file_resp.json()["id"])
                file_ver = create_file_resp.json()["version"]

                append_resp = client.post(
                    f"{ANALYSIS}/datasets/{file_ds_id}/batches",
                    headers=headers,
                    json={
                        "expected_version": file_ver,
                        "batch_label": "第二批",
                        "original_filename": "batch2.csv",
                        "xlsx": _b64(csv_b2),
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": [
                            {"index": 1, "name": "collect_id", "kind": "dimension"},
                            {"index": 2, "name": "brand", "kind": "dimension"},
                            {"index": 3, "name": "store", "kind": "dimension"},
                            {"index": 4, "name": "price", "kind": "measure"},
                        ],
                    },
                )
                assert append_resp.status_code == 200, append_resp.text

                # 2.5 通过正式画布与派生数据集接口物化依赖该文件数据集的真实派生快照
                canvas_resp = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=headers,
                    json={
                        "name": "Q3-01 派生来源画布",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "type": "dataset",
                                    "id": "src_1",
                                    "config_version": 1,
                                    "config": {"dataset_id": str(file_ds_id)},
                                },
                                {
                                    "type": "aggregate",
                                    "id": "agg_1",
                                    "config_version": 1,
                                    "config": {
                                        "groups": ["brand"],
                                        "measures": [{"op": "avg", "column": "price", "alias": "avg_price"}],
                                    },
                                },
                            ],
                            "edges": [
                                {
                                    "id": "e1",
                                    "source": "src_1",
                                    "source_port": "output",
                                    "target": "agg_1",
                                    "target_port": "main",
                                    "ordinal": 0,
                                }
                            ],
                        },
                    },
                )
                assert canvas_resp.status_code == 200, canvas_resp.text
                canvas_id = canvas_resp.json()["id"]
                canvas_ver = canvas_resp.json()["version"]

                derived_resp = client.post(
                    f"{ANALYSIS}/derived-datasets",
                    headers=headers,
                    json={
                        "name": "派生均价表",
                        "canvas_id": canvas_id,
                        "canvas_version": canvas_ver,
                        "node_id": "agg_1",
                        "port": "output",
                    },
                )
                assert derived_resp.status_code == 200, derived_resp.text
                derived_id = UUID(derived_resp.json()["id"])

                # 3. 验证服务层分批 PG 落盘 + 持久文件/派生数据集惰性扫描与篡改/撤权 Fail-Fast
                async def _verify_services() -> None:
                    p_eng = create_platform_engine(url)
                    p_fac = create_platform_session_factory(p_eng)
                    pool = TenantEnginePool()
                    try:
                        with bind_config_store(app.state.config_store):
                            async with (
                                p_fac() as p_db,
                                open_tenant_session(tenant_a.tenant_id, platform_session=p_db, engine_pool=pool) as db,
                            ):
                                # (a) 外部只读 PG 服务层分批流式落盘
                                with OutOfCoreWorkspace(
                                    OutOfCoreConfig(memory_mb=64, threads=2, max_temp_mb=128), base_dir=tmp_path
                                ) as ws:
                                    pg_dir = ws.allocate_input_dir("svc_pg")
                                    pg_stream = await extract_analysis_columns_to_parquet(
                                        db,
                                        tenant_id=tenant_a.tenant_id,
                                        source_id=source_id,
                                        secret_box=SecretBox(enc_key),
                                        settings=settings,
                                        table="sales_raw",
                                        columns=["sku", "amount"],
                                        timeout=15,
                                        max_rows=500,
                                        output_dir=pg_dir,
                                        batch_rows=19,
                                    )
                                    assert pg_stream.row_count == 60
                                    assert pg_stream.batch_count == 4
                                    assert len(pg_stream.parquet_paths) == 4
                                    total_amt = (
                                        pl.concat([pl.scan_parquet(p) for p in pg_stream.parquet_paths])
                                        .select(pl.col("amount").sum())
                                        .collect()
                                        .item()
                                    )
                                    assert total_amt == sum((i % 10) + 1 for i in range(60))

                                # (b) 持久文件数据集惰性扫描与 DuckDB 外部扫描
                                ctx = await build_cli_tenant_context(
                                    p_db,
                                    db,
                                    tenant_id=tenant_a.tenant_id,
                                    actor_account_id=mgr_acc.account_id,
                                    clock=get_clock(),
                                )
                                await db.rollback()
                                await p_db.rollback()
                                file_ds = await db.get(AnalysisDataset, file_ds_id)
                                assert file_ds is not None
                                file_def = DatasetDefinition.model_validate(file_ds.definition)
                                assert file_def.file is not None

                                resolved_paths, _schema, total_rows = await resolve_file_dataset_parquet_sources(
                                    ctx,
                                    db,
                                    dataset_id=file_ds_id,
                                    binding=file_def.file,
                                    settings=settings,
                                    max_rows=1000,
                                )
                                assert len(resolved_paths) == 2
                                assert total_rows == 3

                                lazy_file = await scan_file_dataset_lazy(
                                    ctx,
                                    db,
                                    dataset_id=file_ds_id,
                                    binding=file_def.file,
                                    settings=settings,
                                    max_rows=1000,
                                )
                                assert isinstance(lazy_file, pl.LazyFrame)
                                avg_val = lazy_file.select(pl.col("price").mean()).collect(engine="streaming").item()
                                assert avg_val == 20.0

                                # (c) 派生数据集：验证真实物化快照的惰性读取与流式 SHA-256 校验
                                derived_ds = await db.get(AnalysisDataset, derived_id)
                                assert derived_ds is not None
                                d_path, _d_schema, d_rows = await resolve_derived_dataset_parquet_source(
                                    ctx,
                                    db,
                                    dataset=derived_ds,
                                    settings=settings,
                                    max_rows=1000,
                                )
                                assert d_rows == 1
                                assert d_path.exists()
                                lazy_derived = await scan_derived_dataset_lazy(
                                    ctx,
                                    db,
                                    dataset=derived_ds,
                                    settings=settings,
                                    max_rows=1000,
                                )
                                assert isinstance(lazy_derived, pl.LazyFrame)
                                assert lazy_derived.collect(engine="streaming").to_dicts() == [
                                    {"brand": "星辰", "avg_price": 20.0}
                                ]

                                # (d) 撤销上游文件数据集权限后，派生数据集惰性读取必须 Fail-Fast 拒绝
                                await db.execute(
                                    sa.delete(AnalysisDatasetPolicy).where(
                                        AnalysisDatasetPolicy.dataset_id == file_ds_id
                                    )
                                )
                                await db.commit()
                                with pytest.raises(AppError) as revoke_exc:
                                    await scan_derived_dataset_lazy(
                                        ctx,
                                        db,
                                        dataset=derived_ds,
                                        settings=settings,
                                        max_rows=1000,
                                    )
                                assert revoke_exc.value.code is ErrorCode.PERMISSION_DENIED

                                # (e) 篡改持久文件数据集磁盘 Parquet 字节后，流式 SHA-256 必须 Fail-Fast 拒绝
                                batch_row = await db.scalar(
                                    sa.select(AnalysisFileBatch)
                                    .where(AnalysisFileBatch.dataset_id == file_ds_id)
                                    .limit(1)
                                )
                                assert batch_row is not None
                                sf_row = await db.get(StoredFile, batch_row.stored_file_id)
                                assert sf_row is not None
                                disk_path = resolve_storage_path(
                                    settings.file_storage_root,
                                    StorageNamespace.tenant(tenant_a.tenant_id),
                                    sf_row.storage_key,
                                    file_id=sf_row.id,
                                )
                                original_bytes = disk_path.read_bytes()
                                try:
                                    disk_path.write_bytes(original_bytes + b"TAMPERED")
                                    with pytest.raises(AppError) as tamper_exc:
                                        await scan_file_dataset_lazy(
                                            ctx,
                                            db,
                                            dataset_id=file_ds_id,
                                            binding=file_def.file,
                                            settings=settings,
                                            max_rows=1000,
                                        )
                                    assert tamper_exc.value.code is ErrorCode.INTERNAL_ERROR
                                finally:
                                    disk_path.write_bytes(original_bytes)
                    finally:
                        await pool.dispose_all()
                        await p_eng.dispose()

                asyncio.run(_verify_services())
        finally:
            asyncio.run(cleanup_golden_sample(sample))
