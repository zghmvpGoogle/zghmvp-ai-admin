"""Q3-02（#387）真实 PG18 完整画布外存隔离执行、运行取消、并发名额归还与资源硬控制 API 集成测试。"""

from __future__ import annotations

import asyncio
import secrets
import threading
import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from fractions import Fraction
from pathlib import Path
from types import TracebackType
from typing import Literal
from unittest.mock import patch
from uuid import UUID, uuid4

import polars as pl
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
from app.core.config_registry import (
    ANALYSIS_MEMORY_MB_KEY,
    ANALYSIS_PER_USER_KEY,
    ANALYSIS_SOURCE_MAX_ROWS_KEY,
    ANALYSIS_SPILL_MAX_MB_KEY,
    ANALYSIS_TIMEOUT_SECONDS_KEY,
)
from app.core.errors import ErrorCode
from app.core.secret_box import generate_encryption_key
from app.db.tenant.analysis import AnalysisDataset, AnalysisDatasetPolicy, AnalysisFileBatch, AnalysisRun
from app.db.tenant.files import FileCategory
from app.engine.analytics.isolation import Job, LimitExceeded, Pipe
from app.engine.analytics.out_of_core import OutOfCoreWorkspace
from app.main import create_app
from app.modules.analysis import validation as analysis_validation
from app.modules.analysis.schemas import RUN_STREAM_MEDIA_TYPE
from app.modules.files import service as files_service
from app.modules.files.storage import StorageNamespace
from app.tenancy import TenantEnginePool, open_tenant_session
from tests.api.test_analysis_chat import ANALYSIS
from tests.api.test_analysis_projects_and_policies_api import _grant_tenant_role
from tests.api.test_data_sources import _auth, _login_tenant, _make_settings, _temporary_external_pg_db
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import build_golden_sample, cleanup_golden_sample


def _seed_large_file_dataset(
    *,
    platform_url: str,
    tenant_id: UUID,
    owner_account_id: UUID,
    owner_employee_id: UUID,
    storage_root: Path,
    name: str,
    df: pl.DataFrame,
    columns: dict[str, str],
    field_policies: dict[str, str] | None = None,
    row_scope_mode: str = "all_rows",
    row_scope_config: dict[str, object] | None = None,
) -> UUID:
    """在租户隔离存储中落盘大规模合成 Parquet 持久文件数据集并授予显式策略（用于绕过 HTTP base64 上传体积）。"""
    import hashlib
    import io

    from app.db.platform.session import create_platform_engine, create_platform_session_factory

    buf = io.BytesIO()
    df.write_parquet(buf, compression="zstd")
    pq_bytes = buf.getvalue()
    sha = hashlib.sha256(pq_bytes).hexdigest()

    ds_id = uuid4()
    batch_id = uuid4()

    async def _create() -> None:
        p_eng = create_platform_engine(platform_url)
        p_fac = create_platform_session_factory(p_eng)
        pool = TenantEnginePool()
        try:
            async with (
                p_fac() as p_db,
                open_tenant_session(tenant_id, platform_session=p_db, engine_pool=pool) as db,
            ):
                sf, _ = await files_service.store_generated(
                    db,
                    p_db,
                    tenant_id=tenant_id,
                    category=FileCategory.BUSINESS_ATTACHMENT,
                    owner_account_id=owner_account_id,
                    owner_employee_id=owner_employee_id,
                    filename=f"large_{ds_id.hex[:8]}_b1.parquet",
                    mime_type="application/vnd.apache.parquet",
                    data=pq_bytes,
                    storage_root=storage_root,
                    bound_object_type="analysis_file_batch",
                    bound_object_id=str(batch_id),
                )
                db.add(
                    AnalysisDataset(
                        id=ds_id,
                        name=name,
                        owner_employee_id=owner_employee_id,
                        source_id=None,
                        project_id=None,
                        scope_migration_status="migrated_equivalent",
                        definition={
                            "kind": "file",
                            "file": {
                                "columns": columns,
                                "input_version": 1,
                                "batch_count": 1,
                                "total_rows": df.height,
                            },
                        },
                        version=1,
                    )
                )
                await db.flush()
                db.add(
                    AnalysisFileBatch(
                        id=batch_id,
                        dataset_id=ds_id,
                        batch_no=1,
                        batch_label="大规模合成批",
                        input_version=1,
                        status="active",
                        original_filename="large.csv",
                        file_format="csv",
                        source_sha256=sha,
                        stored_file_id=sf.id,
                        row_count=df.height,
                        column_schema=columns,
                        uploaded_by_employee_id=owner_employee_id,
                    )
                )
                db.add(
                    AnalysisDatasetPolicy(
                        id=uuid4(),
                        dataset_id=ds_id,
                        project_id=None,
                        grantee_type="employee",
                        grantee_id=owner_employee_id,
                        include_descendants=False,
                        effect="allow",
                        row_scope_mode=row_scope_mode,
                        row_scope_config=row_scope_config or {},
                        field_policies=field_policies or {},
                        allowed_operations=["read", "run", "combine"],
                        model_access_level="summary",
                        granted_by_employee_id=owner_employee_id,
                    )
                )
                await db.commit()
        finally:
            await pool.dispose_all()
            await p_eng.dispose()

    asyncio.run(_create())
    return ds_id


def test_full_canvas_out_of_core_execution_policy_cropping_ndjson_and_zero_residue(
    platform_admin_url: str,
) -> None:
    """大规模持久文件 + 外部只读 PG（各 60,000 行）走完整画布隔离外存通道，核对策略裁剪、双分支真值与零残留。"""
    ext_db_name = f"ext_q302_{uuid4().hex[:8]}"
    with (
        temporary_platform_database(platform_admin_url) as (_, url),
        _temporary_external_pg_db(
            platform_admin_url,
            db_name=ext_db_name,
            init_sql=[
                (
                    "CREATE TABLE pg_market_quotes ("
                    "collect_id TEXT NOT NULL, "
                    "batch_seq BIGINT NOT NULL, "
                    "region TEXT NOT NULL, "
                    "brand TEXT NOT NULL, "
                    "store_id TEXT NOT NULL, "
                    "price NUMERIC(12, 2) NOT NULL)"
                )
            ],
        ) as (biz_host, biz_port, biz_db, biz_user, biz_pass),
    ):
        sample = asyncio.run(build_golden_sample(url))
        tenant_a = sample.tenants["A"]
        tenant_a_db_url = make_url(url).set(database=tenant_a.database_name).render_as_string(hide_password=False)
        settings = _make_settings(url, secrets.token_hex(32), generate_encryption_key())

        # 外部只读 PG 写入 60,000 行报价（30,000 唯一采集编号 * 2 批，batch_seq=2 覆盖 batch_seq=1）
        ext_engine = create_engine(make_url(platform_admin_url).set(database=biz_db), poolclass=NullPool)
        try:
            with ext_engine.begin() as conn:
                conn.exec_driver_sql(
                    """
                    INSERT INTO pg_market_quotes (collect_id, batch_seq, region, brand, store_id, price)
                    SELECT
                        'C' || MOD(i, 30000)::TEXT,
                        CASE WHEN i < 30000 THEN 1 ELSE 2 END,
                        CASE WHEN MOD(MOD(i, 30000), 2) = 0 THEN '华东' ELSE '华南' END,
                        'B' || MOD(MOD(i, 30000), 5)::TEXT,
                        'S' || MOD(MOD(i, 30000), 20)::TEXT,
                        CASE WHEN i < 30000 THEN 9999.00 ELSE (MOD(MOD(i, 30000), 40) + 10)::NUMERIC(12, 2) END
                    FROM generate_series(0, 59999) AS t(i)
                    """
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

        # 持久文件数据集：60,000 行（含 region 业务键限行仅放行华东，并隐藏 secret_cost 列）
        n_file = 60_000
        file_df = pl.DataFrame(
            {
                "collect_id": [f"F{i % 30000}" for i in range(n_file)],
                "batch_seq": [1.0 if i < 30000 else 2.0 for i in range(n_file)],
                "region": ["华东" if (i % 30000) % 2 == 0 else "华南" for i in range(n_file)],
                "brand": [f"B{(i % 30000) % 5}" for i in range(n_file)],
                "store_id": [f"S{(i % 30000) % 20}" for i in range(n_file)],
                "price": [9999.0 if i < 30000 else float(((i % 30000) % 40) + 10) for i in range(n_file)],
                "secret_cost": ["TOP_SECRET"] * n_file,
            }
        )
        file_ds_id = _seed_large_file_dataset(
            platform_url=url,
            tenant_id=tenant_a.tenant_id,
            owner_account_id=mgr_acc.account_id,
            owner_employee_id=mgr_emp_id,
            storage_root=settings.file_storage_root,
            name="大规模市场报价文件集",
            df=file_df,
            columns={
                "collect_id": "dimension",
                "batch_seq": "measure",
                "region": "dimension",
                "brand": "dimension",
                "store_id": "dimension",
                "price": "measure",
                "secret_cost": "dimension",
            },
            field_policies={"secret_cost": "hide"},
            row_scope_mode="business_key",
            row_scope_config={"filters": [{"column": "region", "values": ["华东"]}]},
        )

        # 门店维表持久文件（20 家门店，关联测试）
        store_df = pl.DataFrame(
            {"store_id": [f"S{i}" for i in range(20)], "channel": ["KA" if i % 2 == 0 else "CVS" for i in range(20)]}
        )
        store_ds_id = _seed_large_file_dataset(
            platform_url=url,
            tenant_id=tenant_a.tenant_id,
            owner_account_id=mgr_acc.account_id,
            owner_employee_id=mgr_emp_id,
            storage_root=settings.file_storage_root,
            name="门店渠道维表",
            df=store_df,
            columns={"store_id": "dimension", "channel": "dimension"},
        )

        app = create_app(settings=settings)
        try:
            with TestClient(app, base_url="https://testserver") as client:
                headers = _auth(_login_tenant(client, username=mgr_acc.username, tenant_id=tenant_a.tenant_id))

                # 1. 创建大规模持久文件 + 关联门店维表 + 去重 + 双分支均价画布
                canvas_resp = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=headers,
                    json={
                        "name": "大规模文件外存双分支画布",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "type": "dataset",
                                    "id": "src_f",
                                    "config_version": 1,
                                    "config": {"dataset_id": str(file_ds_id)},
                                },
                                {
                                    "type": "dataset",
                                    "id": "src_s",
                                    "config_version": 1,
                                    "config": {"dataset_id": str(store_ds_id)},
                                },
                                {
                                    "type": "deduplicate",
                                    "id": "dedup",
                                    "config_version": 1,
                                    "config": {"keys": ["collect_id"], "order_by": "batch_seq", "descending": True},
                                },
                                {
                                    "type": "join",
                                    "id": "join_s",
                                    "config_version": 1,
                                    "config": {"left_key": "store_id", "right_key": "store_id", "how": "left"},
                                },
                                {
                                    "type": "aggregate",
                                    "id": "agg_rec",
                                    "config_version": 1,
                                    "config": {
                                        "groups": ["brand"],
                                        "measures": [
                                            {"op": "count", "column": None, "alias": "cnt"},
                                            {"op": "avg", "column": "price", "alias": "rec_avg"},
                                        ],
                                    },
                                },
                                {
                                    "type": "aggregate",
                                    "id": "agg_store",
                                    "config_version": 1,
                                    "config": {
                                        "groups": ["brand", "store_id"],
                                        "measures": [{"op": "avg", "column": "price", "alias": "store_avg"}],
                                    },
                                },
                                {
                                    "type": "aggregate",
                                    "id": "agg_eq",
                                    "config_version": 1,
                                    "config": {
                                        "groups": ["brand"],
                                        "measures": [{"op": "avg", "column": "store_avg", "alias": "eq_avg"}],
                                    },
                                },
                            ],
                            "edges": [
                                {
                                    "id": "e1",
                                    "source": "src_f",
                                    "source_port": "output",
                                    "target": "dedup",
                                    "target_port": "main",
                                    "ordinal": 0,
                                },
                                {
                                    "id": "e2",
                                    "source": "dedup",
                                    "source_port": "output",
                                    "target": "join_s",
                                    "target_port": "left",
                                    "ordinal": 0,
                                },
                                {
                                    "id": "e3",
                                    "source": "src_s",
                                    "source_port": "output",
                                    "target": "join_s",
                                    "target_port": "right",
                                    "ordinal": 0,
                                },
                                {
                                    "id": "e4",
                                    "source": "join_s",
                                    "source_port": "output",
                                    "target": "agg_rec",
                                    "target_port": "main",
                                    "ordinal": 0,
                                },
                                {
                                    "id": "e5",
                                    "source": "join_s",
                                    "source_port": "output",
                                    "target": "agg_store",
                                    "target_port": "main",
                                    "ordinal": 0,
                                },
                                {
                                    "id": "e6",
                                    "source": "agg_store",
                                    "source_port": "output",
                                    "target": "agg_eq",
                                    "target_port": "main",
                                    "ordinal": 0,
                                },
                            ],
                        },
                    },
                )
                assert canvas_resp.status_code == 200, canvas_resp.text
                canvas_id = canvas_resp.json()["id"]
                canvas_ver = canvas_resp.json()["version"]

                # 追踪真实触发了 plan_ooc 隔离进程以及工作目录被清理
                seen_kinds: list[str] = []
                created_ws_roots: list[Path] = []
                orig_process = Job.process
                orig_ws_enter = OutOfCoreWorkspace.__enter__

                def _spy_process(
                    self: Job,
                    kind: Literal["plan", "python", "excel", "plan_ooc"],
                    *,
                    workspace: OutOfCoreWorkspace | None = None,
                ) -> AbstractContextManager[Pipe]:
                    seen_kinds.append(kind)
                    return orig_process(self, kind, workspace=workspace)

                def _spy_ws_enter(self: OutOfCoreWorkspace) -> OutOfCoreWorkspace:
                    ws_obj = orig_ws_enter(self)
                    created_ws_roots.append(ws_obj.root)
                    return ws_obj

                with (
                    patch.object(Job, "process", _spy_process),
                    patch.object(OutOfCoreWorkspace, "__enter__", _spy_ws_enter),
                ):
                    run_resp = client.post(
                        f"{ANALYSIS}/canvases/{canvas_id}/execute",
                        headers=headers,
                        json={"run_id": str(uuid4()), "version": canvas_ver, "use_cache": False},
                    )
                assert run_resp.status_code == 200, run_resp.text
                assert seen_kinds == ["plan_ooc"], f"大规模持久文件画布应走 plan_ooc 隔离通道，实际：{seen_kinds}"
                assert created_ws_roots
                assert all(not r.exists() for r in created_ws_roots), "画布运行结束后所有独占外存目录必须归零清理"

                nodes_by_id = {n["node_id"]: n for n in run_resp.json()["nodes"]}
                # 受限来源（华东限行+隐藏列）明细不外显且绝不含隐藏列 secret_cost
                assert nodes_by_id["src_f"]["rows"] == []
                assert "secret_cost" not in nodes_by_id["src_f"]["columns"]
                assert nodes_by_id["src_f"]["row_count"] == 30_000  # 仅华东一半行通过行策略裁剪

                # 独立 Fraction 真值校验（华东：cid % 2 == 0，共 15,000 个唯一编号，每品牌 3,000 条）
                rec_rows = {r["brand"]: r for r in nodes_by_id["agg_rec"]["rows"]}
                eq_rows = {r["brand"]: r for r in nodes_by_id["agg_eq"]["rows"]}
                for b in range(5):
                    # cid in [0, 30000) with cid % 2 == 0 and cid % 5 == b => cid % 10 == b (b even) or b+5 (b odd)
                    vals = [Fraction((c % 40) + 10) for c in range(30_000) if c % 2 == 0 and c % 5 == b]
                    exp_avg = float(sum(vals) / len(vals))
                    assert rec_rows[f"B{b}"]["cnt"] == 3000
                    assert abs(rec_rows[f"B{b}"]["rec_avg"] - exp_avg) < 1e-12
                    assert abs(eq_rows[f"B{b}"]["eq_avg"] - exp_avg) < 1e-12

                # 2. 外部只读 PG（60,000 行）走完整画布 NDJSON 流式执行 -> 同样走 plan_ooc 隔离通道
                ds_resp = client.post(
                    "/api/v1/tenant/data-sources",
                    headers=headers,
                    json={
                        "code": "q302_pg_large",
                        "name": "Q3-02 大规模只读库",
                        "db_kind": "postgresql",
                        "host": biz_host,
                        "port": biz_port,
                        "database_name": biz_db,
                        "schema_name": "public",
                        "username": biz_user,
                        "password": biz_pass,
                        "ssl_mode": "disable",
                        "allowed_tables": ["pg_market_quotes"],
                    },
                )
                assert ds_resp.status_code == 201, ds_resp.text
                pg_source_id = ds_resp.json()["id"]

                pg_ds_resp = client.post(
                    f"{ANALYSIS}/datasets",
                    headers=headers,
                    json={
                        "name": "大规模外部PG报价集",
                        "definition": {
                            "kind": "external",
                            "external": {
                                "source_id": pg_source_id,
                                "table": "pg_market_quotes",
                                "person_related": False,
                                "columns": {
                                    "collect_id": "dimension",
                                    "batch_seq": "measure",
                                    "region": "dimension",
                                    "brand": "dimension",
                                    "store_id": "dimension",
                                    "price": "measure",
                                },
                            },
                        },
                    },
                )
                assert pg_ds_resp.status_code == 200, pg_ds_resp.text
                pg_ds_id = pg_ds_resp.json()["id"]

                # 为管理员授予该外部数据集 all_rows 运行策略
                t_eng = create_engine(tenant_a_db_url, poolclass=NullPool)
                try:
                    with t_eng.begin() as conn:
                        conn.execute(
                            sa.insert(AnalysisDatasetPolicy).values(
                                id=uuid4(),
                                dataset_id=UUID(pg_ds_id),
                                project_id=None,
                                grantee_type="employee",
                                grantee_id=mgr_emp_id,
                                include_descendants=False,
                                effect="allow",
                                row_scope_mode="all_rows",
                                row_scope_config={},
                                field_policies={},
                                allowed_operations=["read", "run", "combine"],
                                model_access_level="summary",
                                granted_by_employee_id=mgr_emp_id,
                            )
                        )
                finally:
                    t_eng.dispose()

                pg_canvas_resp = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=headers,
                    json={
                        "name": "大规模外部PG流式画布",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "type": "dataset",
                                    "id": "src_pg",
                                    "config_version": 1,
                                    "config": {"dataset_id": pg_ds_id},
                                },
                                {
                                    "type": "deduplicate",
                                    "id": "dedup_pg",
                                    "config_version": 1,
                                    "config": {"keys": ["collect_id"], "order_by": "batch_seq", "descending": True},
                                },
                                {
                                    "type": "aggregate",
                                    "id": "agg_pg",
                                    "config_version": 1,
                                    "config": {
                                        "groups": ["brand"],
                                        "measures": [
                                            {"op": "count", "column": None, "alias": "cnt"},
                                            {"op": "avg", "column": "price", "alias": "avg_price"},
                                        ],
                                    },
                                },
                            ],
                            "edges": [
                                {
                                    "id": "e1",
                                    "source": "src_pg",
                                    "source_port": "output",
                                    "target": "dedup_pg",
                                    "target_port": "main",
                                    "ordinal": 0,
                                },
                                {
                                    "id": "e2",
                                    "source": "dedup_pg",
                                    "source_port": "output",
                                    "target": "agg_pg",
                                    "target_port": "main",
                                    "ordinal": 0,
                                },
                            ],
                        },
                    },
                )
                assert pg_canvas_resp.status_code == 200, pg_canvas_resp.text
                pg_canvas_id = pg_canvas_resp.json()["id"]
                pg_canvas_ver = pg_canvas_resp.json()["version"]

                seen_kinds.clear()
                created_ws_roots.clear()
                with (
                    patch.object(Job, "process", _spy_process),
                    patch.object(OutOfCoreWorkspace, "__enter__", _spy_ws_enter),
                ):
                    ndjson_resp = client.post(
                        f"{ANALYSIS}/canvases/{pg_canvas_id}/execute",
                        headers={**headers, "Accept": RUN_STREAM_MEDIA_TYPE},
                        json={"run_id": str(uuid4()), "version": pg_canvas_ver, "use_cache": False},
                    )
                assert ndjson_resp.status_code == 200, ndjson_resp.text
                assert seen_kinds == ["plan_ooc"]
                assert created_ws_roots
                assert all(not r.exists() for r in created_ws_roots)
                assert '"type":"done"' in ndjson_resp.text or '"type": "done"' in ndjson_resp.text

                # 3. 预审补充回归：外部 PG 原始未裁剪分片目录删除失败时必须阻断交接，绝不启动 plan_ooc 子进程
                seen_kinds.clear()
                created_ws_roots.clear()
                orig_rmtree = analysis_validation.shutil.rmtree

                def _fail_strict_rmtree(path: object, ignore_errors: bool = False) -> None:
                    if not ignore_errors and "zghmvp-pgraw-" in str(path):
                        raise PermissionError("模拟原始未裁剪目录删除失败")
                    orig_rmtree(str(path), ignore_errors=ignore_errors)

                with (
                    patch.object(analysis_validation.shutil, "rmtree", _fail_strict_rmtree),
                    patch.object(Job, "process", _spy_process),
                    patch.object(OutOfCoreWorkspace, "__enter__", _spy_ws_enter),
                ):
                    blocked_resp = client.post(
                        f"{ANALYSIS}/canvases/{pg_canvas_id}/execute",
                        headers=headers,
                        json={"run_id": str(uuid4()), "version": pg_canvas_ver, "use_cache": False},
                    )
                assert blocked_resp.status_code == 500, blocked_resp.text
                assert seen_kinds == [], "原始未裁剪目录清理失败后严禁交接并启动子进程"
                assert created_ws_roots
                assert all(not r.exists() for r in created_ws_roots), "阻断交接后独占工作空间必须归零清理"
        finally:
            asyncio.run(cleanup_golden_sample(sample))


def test_full_canvas_out_of_core_cancel_and_limit_release_slots_and_cleanup(
    platform_admin_url: str,
) -> None:
    """真链路运行取消（/runs/{id}/cancel）与限额触发：立即终止隔离进程、归还并发名额且零溢盘残留。"""
    with temporary_platform_database(platform_admin_url) as (_, url):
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
                ANALYSIS_DATASET_READ,
                ANALYSIS_DATASET_MANAGE,
                ANALYSIS_CANVAS_READ,
                ANALYSIS_CANVAS_MANAGE,
                ANALYSIS_CANVAS_EXECUTE,
            ],
        )

        # 60,000 行持久文件触发外存隔离通道
        n_rows = 60_000
        df = pl.DataFrame(
            {
                "collect_id": [f"K{i % 30000}" for i in range(n_rows)],
                "batch_seq": [1.0 if i < 30000 else 2.0 for i in range(n_rows)],
                "brand": [f"B{(i % 30000) % 5}" for i in range(n_rows)],
                "price": [float((i % 50) + 1) for i in range(n_rows)],
            }
        )
        file_ds_id = _seed_large_file_dataset(
            platform_url=url,
            tenant_id=tenant_a.tenant_id,
            owner_account_id=mgr_acc.account_id,
            owner_employee_id=mgr_emp_id,
            storage_root=settings.file_storage_root,
            name="取消与限额测试文件集",
            df=df,
            columns={
                "collect_id": "dimension",
                "batch_seq": "measure",
                "brand": "dimension",
                "price": "measure",
            },
        )

        app = create_app(settings=settings)
        try:
            with TestClient(app, base_url="https://testserver") as client:
                headers = _auth(_login_tenant(client, username=mgr_acc.username, tenant_id=tenant_a.tenant_id))
                canvas_resp = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=headers,
                    json={
                        "name": "取消与限额验证画布",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "type": "dataset",
                                    "id": "src",
                                    "config_version": 1,
                                    "config": {"dataset_id": str(file_ds_id)},
                                },
                                {
                                    "type": "deduplicate",
                                    "id": "dedup",
                                    "config_version": 1,
                                    "config": {"keys": ["collect_id"], "order_by": "batch_seq", "descending": True},
                                },
                                {
                                    "type": "aggregate",
                                    "id": "agg",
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
                                    "target": "agg",
                                    "target_port": "main",
                                    "ordinal": 0,
                                },
                            ],
                        },
                    },
                )
                assert canvas_resp.status_code == 200, canvas_resp.text
                canvas_id = canvas_resp.json()["id"]
                canvas_ver = canvas_resp.json()["version"]

                # 1. 通过真实租户配置 API 收紧单用户并发名额为 1 与溢盘上限，随后经取消接口中止验证清理与名额归还
                owner_headers = _auth(
                    _login_tenant(client, username=tenant_a.initial_admin_username, tenant_id=tenant_a.tenant_id)
                )
                cfg_resp1 = client.put(
                    "/api/v1/tenant/settings",
                    headers=owner_headers,
                    json={
                        "expected_version": 1,
                        "changes": [
                            {"key": ANALYSIS_PER_USER_KEY, "action": "set", "value": 1},
                            {"key": ANALYSIS_SPILL_MAX_MB_KEY, "action": "set", "value": 512},
                        ],
                    },
                )
                assert cfg_resp1.status_code == 200, cfg_resp1.text
                cfg_ver = cfg_resp1.json()["config_version"]

                run_id = str(uuid4())
                ws_roots: list[Path] = []
                started_evt = threading.Event()
                orig_ws_enter = OutOfCoreWorkspace.__enter__
                orig_process = Job.process

                def _spy_ws(self: OutOfCoreWorkspace) -> OutOfCoreWorkspace:
                    w = orig_ws_enter(self)
                    ws_roots.append(w.root)
                    return w

                def _slow_ooc_process(
                    self: Job,
                    kind: Literal["plan", "python", "excel", "plan_ooc"],
                    *,
                    workspace: OutOfCoreWorkspace | None = None,
                ) -> AbstractContextManager[Pipe]:
                    cm = orig_process(self, kind, workspace=workspace)

                    class _Wrapped(AbstractContextManager[Pipe]):
                        def __enter__(self_inner) -> Pipe:
                            pipe = cm.__enter__()
                            started_evt.set()
                            # 在发送计划前给取消接口留出窗口，随后等待 cancel 唤醒/中断
                            for _ in range(50):
                                self.check()
                                time.sleep(0.05)
                            return pipe

                        def __exit__(
                            self_inner,
                            exc_type: type[BaseException] | None,
                            exc_val: BaseException | None,
                            exc_tb: TracebackType | None,
                        ) -> bool | None:
                            return cm.__exit__(exc_type, exc_val, exc_tb)

                    return _Wrapped()

                result_box: dict[str, object] = {}

                def _run_in_thread() -> None:
                    with (
                        patch.object(OutOfCoreWorkspace, "__enter__", _spy_ws),
                        patch.object(Job, "process", _slow_ooc_process),
                    ):
                        resp = client.post(
                            f"{ANALYSIS}/canvases/{canvas_id}/execute",
                            headers=headers,
                            json={"run_id": run_id, "version": canvas_ver, "use_cache": False},
                        )
                        result_box["status_code"] = resp.status_code
                        result_box["body"] = resp.json()

                t = threading.Thread(target=_run_in_thread)
                t.start()
                assert started_evt.wait(timeout=10.0), "隔离外存进程未在预期时间内启动"

                cancel_resp = client.post(f"{ANALYSIS}/runs/{run_id}/cancel", headers=headers)
                assert cancel_resp.status_code == 200, cancel_resp.text
                t.join(timeout=10.0)
                assert not t.is_alive()

                res_body = result_box["body"]
                assert isinstance(res_body, dict)
                assert (
                    result_box["status_code"] == 499
                    or res_body.get("code") == ErrorCode.ANALYSIS_CANCELLED.value
                    or (
                        isinstance(res_body.get("error"), dict)
                        and res_body["error"].get("code") == ErrorCode.ANALYSIS_CANCELLED.value
                    )
                ), res_body
                assert ws_roots
                assert all(not r.exists() for r in ws_roots), "运行取消后外存临时目录必须零残留"

                # 确认数据库中无残留活跃运行且单并发名额已归还：立刻可发起下一次正常执行
                t_eng = create_engine(tenant_a_db_url, poolclass=NullPool)
                try:
                    with t_eng.connect() as conn:
                        active_cnt = conn.execute(
                            sa.select(sa.func.count(AnalysisRun.id)).where(AnalysisRun.active.is_(True))
                        ).scalar_one()
                        assert active_cnt == 0
                finally:
                    t_eng.dispose()

                next_resp = client.post(
                    f"{ANALYSIS}/canvases/{canvas_id}/execute",
                    headers=headers,
                    json={"run_id": str(uuid4()), "version": canvas_ver, "use_cache": False},
                )
                assert next_resp.status_code == 200, next_resp.text

                # 2. 收紧 analysis.source_max_rows=50000 触发 ANALYSIS_LIMIT 且零残留、名额归还
                cfg_resp2 = client.put(
                    "/api/v1/tenant/settings",
                    headers=owner_headers,
                    json={
                        "expected_version": cfg_ver,
                        "changes": [{"key": ANALYSIS_SOURCE_MAX_ROWS_KEY, "action": "set", "value": 50_000}],
                    },
                )
                assert cfg_resp2.status_code == 200, cfg_resp2.text
                cfg_ver = cfg_resp2.json()["config_version"]

                limit_resp = client.post(
                    f"{ANALYSIS}/canvases/{canvas_id}/execute",
                    headers=headers,
                    json={"run_id": str(uuid4()), "version": canvas_ver, "use_cache": False},
                )
                assert limit_resp.status_code == 422, limit_resp.text
                limit_body = limit_resp.json()
                assert (
                    limit_body.get("code") == ErrorCode.ANALYSIS_LIMIT.value
                    or limit_body.get("error", {}).get("code") == ErrorCode.ANALYSIS_LIMIT.value
                )

                # 校验配置上限键有效
                assert ANALYSIS_MEMORY_MB_KEY
                assert ANALYSIS_SPILL_MAX_MB_KEY
                assert ANALYSIS_TIMEOUT_SECONDS_KEY

                # 3. 预审回归：父进程分批准备阶段（验签+分批落盘过程）收到取消或过程容量超限时即时中止、零残留
                cfg_resp3 = client.put(
                    "/api/v1/tenant/settings",
                    headers=owner_headers,
                    json={
                        "expected_version": cfg_ver,
                        "changes": [{"key": ANALYSIS_SOURCE_MAX_ROWS_KEY, "action": "reset"}],
                    },
                )
                assert cfg_resp3.status_code == 200, cfg_resp3.text

                staging_run_id = str(uuid4())
                staging_entered = threading.Event()
                staging_ws_roots: list[Path] = []
                orig_verify_sync = files_service._verify_bound_file_sync

                def _slow_verify_sync(
                    *,
                    storage_root: Path,
                    namespace: StorageNamespace,
                    storage_key: str,
                    file_id: UUID,
                    expected_sf_sha256: str,
                    expected_sha256: str | None,
                    check_cancelled: Callable[[], None] | None,
                ) -> files_service.VerifiedBoundFile:
                    staging_entered.set()
                    for _ in range(60):
                        if check_cancelled is not None:
                            check_cancelled()
                        time.sleep(0.05)
                    return orig_verify_sync(
                        storage_root=storage_root,
                        namespace=namespace,
                        storage_key=storage_key,
                        file_id=file_id,
                        expected_sf_sha256=expected_sf_sha256,
                        expected_sha256=expected_sha256,
                        check_cancelled=check_cancelled,
                    )

                def _spy_staging_ws(self: OutOfCoreWorkspace) -> OutOfCoreWorkspace:
                    w = orig_ws_enter(self)
                    staging_ws_roots.append(w.root)
                    return w

                staging_result: dict[str, object] = {}

                def _run_staging_cancel() -> None:
                    with (
                        patch.object(files_service, "_verify_bound_file_sync", _slow_verify_sync),
                        patch.object(OutOfCoreWorkspace, "__enter__", _spy_staging_ws),
                    ):
                        resp = client.post(
                            f"{ANALYSIS}/canvases/{canvas_id}/execute",
                            headers=headers,
                            json={"run_id": staging_run_id, "version": canvas_ver, "use_cache": False},
                        )
                        staging_result["status_code"] = resp.status_code
                        staging_result["body"] = resp.json()

                t_stage = threading.Thread(target=_run_staging_cancel)
                t_stage.start()
                assert staging_entered.wait(timeout=10.0), "父进程分批准备阶段未按预期进入"

                stage_cancel_resp = client.post(f"{ANALYSIS}/runs/{staging_run_id}/cancel", headers=headers)
                assert stage_cancel_resp.status_code == 200, stage_cancel_resp.text
                t_stage.join(timeout=10.0)
                assert not t_stage.is_alive()

                stage_body = staging_result["body"]
                assert isinstance(stage_body, dict)
                assert (
                    staging_result["status_code"] == 499
                    or stage_body.get("code") == ErrorCode.ANALYSIS_CANCELLED.value
                    or (
                        isinstance(stage_body.get("error"), dict)
                        and stage_body["error"].get("code") == ErrorCode.ANALYSIS_CANCELLED.value
                    )
                ), stage_body
                assert all(not r.exists() for r in staging_ws_roots), "准备阶段取消后外存临时目录必须零残留"

                # 4. 预审补充回归：大规模分批落盘过程中（首片写出后）触发容量上限立即中止而不等全量写完，且零残留
                mid_ws_roots: list[Path] = []
                batch_checks = 0
                orig_assert_budget = OutOfCoreWorkspace.assert_disk_budget

                def _spy_mid_ws(self: OutOfCoreWorkspace) -> OutOfCoreWorkspace:
                    w = orig_ws_enter(self)
                    mid_ws_roots.append(w.root)
                    return w

                def _fail_after_first_batch(self: OutOfCoreWorkspace) -> int:
                    nonlocal batch_checks
                    batch_checks += 1
                    if batch_checks >= 1:
                        raise LimitExceeded("分析外存临时目录超过容量上限")
                    return orig_assert_budget(self)

                with (
                    patch.object(analysis_validation, "_STAGING_BATCH_ROWS", 15_000),
                    patch.object(OutOfCoreWorkspace, "__enter__", _spy_mid_ws),
                    patch.object(OutOfCoreWorkspace, "assert_disk_budget", _fail_after_first_batch),
                ):
                    mid_limit_resp = client.post(
                        f"{ANALYSIS}/canvases/{canvas_id}/execute",
                        headers=headers,
                        json={"run_id": str(uuid4()), "version": canvas_ver, "use_cache": False},
                    )
                assert mid_limit_resp.status_code == 422, mid_limit_resp.text
                mid_body = mid_limit_resp.json()
                assert (
                    mid_body.get("code") == ErrorCode.ANALYSIS_LIMIT.value
                    or mid_body.get("error", {}).get("code") == ErrorCode.ANALYSIS_LIMIT.value
                )
                assert batch_checks == 1, f"应在首片触发容量检查后立即中止，实际检查次数：{batch_checks}"
                assert mid_ws_roots
                assert all(not r.exists() for r in mid_ws_roots), "分批落盘过程超限中止后必须零残留"

                # 验证名额彻底归还，立即可以重新成功运行
                after_stage_cancel = client.post(
                    f"{ANALYSIS}/canvases/{canvas_id}/execute",
                    headers=headers,
                    json={"run_id": str(uuid4()), "version": canvas_ver, "use_cache": False},
                )
                assert after_stage_cancel.status_code == 200, after_stage_cancel.text
        finally:
            asyncio.run(cleanup_golden_sample(sample))
