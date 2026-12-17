"""第 4 批交付整改（#413 / BL-015）画布历史版本输入数据快照、老快照未知语义与迁移回归（真实 PG18）。"""

from __future__ import annotations

import asyncio
import base64
import json
import secrets
from datetime import UTC, datetime
from uuid import UUID, uuid4

import sqlalchemy as sa
from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool

from app.core.secret_box import generate_encryption_key
from app.core.settings import AppEnv, Settings
from app.db.tenant.analysis import AnalysisCanvasVersion
from app.main import create_app
from app.tenancy import dispose_all_tenant_engines, open_tenant_session
from tests.api.test_q2_01_autonomous_model_decision_api import _headers, _login_tenant
from tests.conftest import (
    ALEMBIC_INI,
    TEST_STORAGE_ROOT,
    temporary_platform_database,
    temporary_tenant_database,
)
from tests.fixtures.permission_matrix_sample import build_golden_sample, cleanup_golden_sample


def _csv_b64(rows: list[str]) -> str:
    return base64.b64encode("\n".join(rows).encode("utf-8")).decode("ascii")


def test_bl015_migration_preserves_legacy_null_snapshots_without_backfill(
    platform_admin_url: str,
) -> None:
    """验证 ade912340023 -> ade912340024 升级后历史版本行保持 NULL（未知），严禁伪造或回填当前版本。"""
    with temporary_tenant_database(platform_admin_url, use_template=False) as (_db_name, tenant_url):
        cfg = AlembicConfig(str(ALEMBIC_INI), ini_section="tenant")
        eng = create_engine(tenant_url, poolclass=NullPool)
        try:
            with eng.connect() as conn:
                cfg.attributes["connection"] = conn
                alembic_command.downgrade(cfg, "ade912340023")
                conn.commit()

            emp_id = uuid4()
            canvas_id = uuid4()
            ver_id = uuid4()
            now = datetime(2026, 12, 17, 2, 0, 0, tzinfo=UTC)
            with eng.begin() as conn:
                conn.execute(
                    sa.text(
                        "INSERT INTO employees (id, employee_type, display_name) VALUES (:id, 'system', '版本迁移员')"
                    ),
                    {"id": emp_id},
                )
                conn.execute(
                    sa.text(
                        "INSERT INTO analysis_canvases "
                        "(id, name, created_by, definition, is_recipe, parameters, confirmations, "
                        "python_provenance, version) "
                        "VALUES (:id, '迁移旧画布', :emp, CAST(:def_json AS jsonb), false, "
                        "CAST('[]' AS jsonb), CAST('{}' AS jsonb), CAST('{}' AS jsonb), 1)"
                    ),
                    {
                        "id": canvas_id,
                        "emp": emp_id,
                        "def_json": json.dumps({"schema_version": 2, "nodes": [], "edges": []}),
                    },
                )
                conn.execute(
                    sa.text(
                        "INSERT INTO analysis_canvas_versions "
                        "(id, canvas_id, version, name, definition, is_recipe, parameters, "
                        "dataset_ids, rule_versions, plan_sha256, created_by, created_at) "
                        "VALUES (:vid, :cid, 1, '迁移旧画布', CAST(:def_json AS jsonb), false, "
                        "CAST('[]' AS jsonb), CAST('[]' AS jsonb), CAST('{}' AS jsonb), :sha, :emp, :now)"
                    ),
                    {
                        "vid": ver_id,
                        "cid": canvas_id,
                        "def_json": json.dumps({"schema_version": 2, "nodes": [], "edges": []}),
                        "sha": "a" * 64,
                        "emp": emp_id,
                        "now": now,
                    },
                )

            with eng.connect() as conn:
                cfg.attributes["connection"] = conn
                alembic_command.upgrade(cfg, "head")
                conn.commit()

            with eng.connect() as conn:
                row = conn.execute(
                    sa.text(
                        "SELECT dataset_versions, file_input_versions FROM analysis_canvas_versions WHERE id = :vid"
                    ),
                    {"vid": ver_id},
                ).one()
                assert row[0] is None
                assert row[1] is None
        finally:
            eng.dispose()


def test_bl015_canvas_versions_record_data_snapshots_diff_and_preserve_legacy_unknown(
    platform_admin_url: str,
) -> None:
    """验证新版记录 dataset_versions/file_input_versions、两版差异对比及无快照老版本明确未知不回填。"""
    enc_key = generate_encryption_key()
    with temporary_platform_database(platform_admin_url) as (_db_name, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        settings = Settings(
            platform_database_url=SecretStr(p_url),
            token_signing_key=SecretStr(secrets.token_hex(32)),
            config_encryption_key=SecretStr(enc_key),
            app_env=AppEnv.TEST,
            file_storage_root=TEST_STORAGE_ROOT,
        )
        app = create_app(settings=settings)
        tenant_a = sample.tenants["A"]
        try:
            with TestClient(app, base_url="https://testserver") as client:
                token = _login_tenant(
                    client,
                    username=tenant_a.initial_admin_username,
                    tenant_id=tenant_a.tenant_id,
                )
                hdr = _headers(token)

                # 1. 创建文件数据集（v1, input_version=1）
                ds_r = client.post(
                    "/api/v1/tenant/analysis/datasets/file",
                    headers=hdr,
                    json={
                        "name": "BL015版本追踪数据表",
                        "original_filename": "v1.csv",
                        "batch_label": "首期",
                        "xlsx": _csv_b64(["brand,price", "华为,100", "苹果,200"]),
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": [
                            {"index": 1, "name": "brand", "kind": "dimension"},
                            {"index": 2, "name": "price", "kind": "measure"},
                        ],
                    },
                )
                assert ds_r.status_code == 200, ds_r.text
                ds_id = str(ds_r.json()["id"])

                # 2. 保存画布 v1 -> 应记录 dataset_versions={ds_id: 1}, file_input_versions={ds_id: 1}
                base_def = {
                    "schema_version": 2,
                    "nodes": [
                        {
                            "id": "src",
                            "type": "dataset",
                            "label": "源表",
                            "config_version": 1,
                            "config": {"dataset_id": ds_id},
                        }
                    ],
                    "edges": [],
                }
                c_r = client.post(
                    "/api/v1/tenant/analysis/canvases",
                    headers=hdr,
                    json={"name": "BL015版本快照画布", "definition": base_def},
                )
                assert c_r.status_code == 200, c_r.text
                canvas_id = str(c_r.json()["id"])

                # 3. 追加文件批次 -> input_version 升为 2
                app_r = client.post(
                    f"/api/v1/tenant/analysis/datasets/{ds_id}/batches",
                    headers=hdr,
                    json={
                        "expected_version": 1,
                        "original_filename": "v2.csv",
                        "batch_label": "二期追加",
                        "xlsx": _csv_b64(["brand,price", "小米,150"]),
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": [
                            {"index": 1, "name": "brand", "kind": "dimension"},
                            {"index": 2, "name": "price", "kind": "measure"},
                        ],
                    },
                )
                assert app_r.status_code == 200, app_r.text

                # 4. 保存画布 v2 -> 应记录 file_input_versions={ds_id: 2}
                u_r = client.post(
                    "/api/v1/tenant/analysis/canvases",
                    headers=hdr,
                    json={
                        "id": canvas_id,
                        "name": "BL015版本快照画布",
                        "version": 1,
                        "note": "追加二期批次后更新",
                        "definition": base_def,
                    },
                )
                assert u_r.status_code == 200, u_r.text

                # 5. 检查版本列表：v1 保持 input=1，v2 为 input=2，live 为 input=2
                list_r = client.get(f"/api/v1/tenant/analysis/canvases/{canvas_id}/versions", headers=hdr)
                assert list_r.status_code == 200, list_r.text
                body = list_r.json()
                assert body["live_file_input_versions"][ds_id] == 2
                assert body["dataset_names"][ds_id] == "BL015版本追踪数据表"
                by_ver = {item["version"]: item for item in body["items"]}
                assert by_ver[1]["data_versions_recorded"] is True
                assert by_ver[1]["file_input_versions"] == {ds_id: 1}
                assert by_ver[2]["data_versions_recorded"] is True
                assert by_ver[2]["file_input_versions"] == {ds_id: 2}

                # 6. 对比 v1 与 v2 -> 可比且精确报告文件批次变化 1 -> 2
                diff_r = client.get(
                    f"/api/v1/tenant/analysis/canvases/{canvas_id}/versions/diff",
                    headers=hdr,
                    params={"from_version": 1, "to_version": 2},
                )
                assert diff_r.status_code == 200, diff_r.text
                diff_body = diff_r.json()
                assert diff_body["data_versions_comparable"] is True
                assert len(diff_body["dataset_version_changes"]) == 1
                chg = diff_body["dataset_version_changes"][0]
                assert chg["dataset_id"] == ds_id
                assert chg["from_file_input_version"] == 1
                assert chg["to_file_input_version"] == 2
                assert chg["change_type"] == "modified"

                # 7. 将 v1 置为历史无快照行（NULL），验证列表与对比均明确未知、绝不用当前值回填
                async def _nullify_v1_snapshot() -> None:
                    async with (
                        app.state.platform_session_factory() as ps,
                        open_tenant_session(
                            tenant_a.tenant_id,
                            platform_session=ps,
                            engine_pool=app.state.tenant_engine_pool,
                        ) as ts,
                    ):
                        await ts.execute(
                            sa.update(AnalysisCanvasVersion)
                            .where(
                                AnalysisCanvasVersion.canvas_id == UUID(canvas_id),
                                AnalysisCanvasVersion.version == 1,
                            )
                            .values(dataset_versions=None, file_input_versions=None)
                        )
                        await ts.commit()

                asyncio.run(_nullify_v1_snapshot())

                list_legacy = client.get(f"/api/v1/tenant/analysis/canvases/{canvas_id}/versions", headers=hdr)
                assert list_legacy.status_code == 200, list_legacy.text
                legacy_by_ver = {item["version"]: item for item in list_legacy.json()["items"]}
                assert legacy_by_ver[1]["data_versions_recorded"] is False
                assert legacy_by_ver[1]["dataset_versions"] is None
                assert legacy_by_ver[1]["file_input_versions"] is None
                assert legacy_by_ver[2]["data_versions_recorded"] is True

                diff_legacy = client.get(
                    f"/api/v1/tenant/analysis/canvases/{canvas_id}/versions/diff",
                    headers=hdr,
                    params={"from_version": 1, "to_version": 2},
                )
                assert diff_legacy.status_code == 200, diff_legacy.text
                dl = diff_legacy.json()
                assert dl["data_versions_comparable"] is False
                assert dl["dataset_version_changes"] == []
                assert "历史未记录" in dl["summary"]
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))
