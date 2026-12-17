"""第 4 批交付整改（#413 / BL-013）节点逐行差异核查与分页快照一致性 API 集成测试（真实 PG18）。"""

from __future__ import annotations

import asyncio
import base64
import secrets
from typing import Any

from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.core.secret_box import generate_encryption_key
from app.core.settings import AppEnv, Settings
from app.main import create_app
from app.tenancy import dispose_all_tenant_engines
from tests.api.test_q2_01_autonomous_model_decision_api import _headers, _login_tenant
from tests.conftest import TEST_STORAGE_ROOT, temporary_platform_database
from tests.fixtures.permission_matrix_sample import build_golden_sample, cleanup_golden_sample


def _csv_b64(rows: list[str]) -> str:
    return base64.b64encode("\n".join(rows).encode("utf-8")).decode("ascii")


def test_bl013_node_diff_pagination_snapshot_conflict_restricted_and_person_blocked(
    platform_admin_url: str,
) -> None:
    """验证同次执行重复行分页、输入批次/参数变更 409、受限源不可逆 HMAC 令牌及涉人零行阻断。"""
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
                admin_token = _login_tenant(
                    client,
                    username=tenant_a.initial_admin_username,
                    tenant_id=tenant_a.tenant_id,
                )
                hdr = _headers(admin_token)

                # 1. 创建含完全相同重复行的文件数据集（6 行，C1 重复 4 次，C2 重复 2 次）
                csv_v1 = _csv_b64(
                    [
                        "collect_id,region,brand,price",
                        "C1,华东,华为,100",
                        "C1,华东,华为,100",
                        "C1,华东,华为,100",
                        "C1,华东,华为,100",
                        "C2,华南,苹果,200",
                        "C2,华南,苹果,200",
                    ]
                )
                ds_r = client.post(
                    "/api/v1/tenant/analysis/datasets/file",
                    headers=hdr,
                    json={
                        "name": "BL013重复行核查表",
                        "original_filename": "dup_v1.csv",
                        "batch_label": "批次1",
                        "xlsx": csv_v1,
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": [
                            {"index": 1, "name": "collect_id", "kind": "dimension"},
                            {"index": 2, "name": "region", "kind": "dimension"},
                            {"index": 3, "name": "brand", "kind": "dimension"},
                            {"index": 4, "name": "price", "kind": "measure"},
                        ],
                    },
                )
                assert ds_r.status_code == 200, ds_r.text
                ds_id = str(ds_r.json()["id"])

                # 2. 创建带参数筛选 + 去重节点的正式画布
                canvas_def: dict[str, Any] = {
                    "schema_version": 2,
                    "nodes": [
                        {
                            "id": "src",
                            "type": "dataset",
                            "label": "源表",
                            "config_version": 1,
                            "config": {"dataset_id": ds_id},
                        },
                        {
                            "id": "flt",
                            "type": "filter",
                            "label": "价格筛选",
                            "config_version": 1,
                            "config": {"column": "price", "op": "ge", "parameter": "min_price"},
                        },
                        {
                            "id": "dedup",
                            "type": "deduplicate",
                            "label": "按编号去重",
                            "config_version": 1,
                            "config": {"keys": ["collect_id"], "order_by": "price", "descending": True},
                        },
                    ],
                    "edges": [
                        {
                            "id": "e1",
                            "source": "src",
                            "source_port": "output",
                            "target": "flt",
                            "target_port": "main",
                            "ordinal": 0,
                        },
                        {
                            "id": "e2",
                            "source": "flt",
                            "source_port": "output",
                            "target": "dedup",
                            "target_port": "main",
                            "ordinal": 0,
                        },
                    ],
                }
                c_r = client.post(
                    "/api/v1/tenant/analysis/canvases",
                    headers=hdr,
                    json={
                        "name": "BL013逐行核查画布",
                        "is_recipe": True,
                        "parameters": [
                            {"name": "min_price", "kind": "number", "default_value": 50},
                        ],
                        "definition": canvas_def,
                    },
                )
                assert c_r.status_code == 200, c_r.text
                canvas_id = str(c_r.json()["id"])
                canvas_ver = int(c_r.json()["version"])

                # 3. 第 1 页 & 第 2 页正常分页，验证重复行不丢且同一 snapshot_token 通过
                p1 = client.post(
                    "/api/v1/tenant/analysis/canvases/inspect-node-diff",
                    headers=hdr,
                    json={
                        "canvas_id": canvas_id,
                        "version": canvas_ver,
                        "candidate": False,
                        "node_id": "dedup",
                        "port": "output",
                        "category": "auto",
                        "page": 1,
                        "page_size": 2,
                        "parameters": {"min_price": 50},
                    },
                )
                assert p1.status_code == 200, p1.text
                b1 = p1.json()
                assert b1["supported"] is True
                assert b1["protected_blocked"] is False
                assert b1["total"] == 4
                assert [r["row_index"] for r in b1["rows"]] == [2, 3]
                snap_token = b1["snapshot_token"]
                assert isinstance(snap_token, str)
                assert len(snap_token) == 64

                p2 = client.post(
                    "/api/v1/tenant/analysis/canvases/inspect-node-diff",
                    headers=hdr,
                    json={
                        "canvas_id": canvas_id,
                        "version": canvas_ver,
                        "candidate": False,
                        "node_id": "dedup",
                        "port": "output",
                        "category": "auto",
                        "page": 2,
                        "page_size": 2,
                        "expected_snapshot_token": snap_token,
                        "parameters": {"min_price": 50},
                    },
                )
                assert p2.status_code == 200, p2.text
                b2 = p2.json()
                assert [r["row_index"] for r in b2["rows"]] == [4, 6]
                assert b2["snapshot_token"] == snap_token

                # 4. 翻页期间参数变化 -> 必须返回 409 node_diff_snapshot_changed
                p2_param_drift = client.post(
                    "/api/v1/tenant/analysis/canvases/inspect-node-diff",
                    headers=hdr,
                    json={
                        "canvas_id": canvas_id,
                        "version": canvas_ver,
                        "candidate": False,
                        "node_id": "dedup",
                        "port": "output",
                        "category": "auto",
                        "page": 2,
                        "page_size": 2,
                        "expected_snapshot_token": snap_token,
                        "parameters": {"min_price": 150},
                    },
                )
                assert p2_param_drift.status_code == 409, p2_param_drift.text
                assert p2_param_drift.json()["detail"]["conflict_kind"] == "node_diff_snapshot_changed"

                # 5. 翻页期间追加新文件批次导致输入变化 -> 旧 snapshot_token 必须 409
                csv_v2 = _csv_b64(["collect_id,region,brand,price", "C2,华南,苹果,200"])
                app_r = client.post(
                    f"/api/v1/tenant/analysis/datasets/{ds_id}/batches",
                    headers=hdr,
                    json={
                        "expected_version": 1,
                        "original_filename": "dup_v2.csv",
                        "batch_label": "批次2",
                        "xlsx": csv_v2,
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": [
                            {"index": 1, "name": "collect_id", "kind": "dimension"},
                            {"index": 2, "name": "region", "kind": "dimension"},
                            {"index": 3, "name": "brand", "kind": "dimension"},
                            {"index": 4, "name": "price", "kind": "measure"},
                        ],
                    },
                )
                assert app_r.status_code == 200, app_r.text

                p2_batch_drift = client.post(
                    "/api/v1/tenant/analysis/canvases/inspect-node-diff",
                    headers=hdr,
                    json={
                        "canvas_id": canvas_id,
                        "version": canvas_ver,
                        "candidate": False,
                        "node_id": "dedup",
                        "port": "output",
                        "category": "auto",
                        "page": 2,
                        "page_size": 2,
                        "expected_snapshot_token": snap_token,
                        "parameters": {"min_price": 50},
                    },
                )
                assert p2_batch_drift.status_code == 409, p2_batch_drift.text
                assert p2_batch_drift.json()["detail"]["conflict_kind"] == "node_diff_snapshot_changed"

                # 重新从第 1 页核查拿到新令牌，总移除行数由 4 变为 5
                p1_fresh = client.post(
                    "/api/v1/tenant/analysis/canvases/inspect-node-diff",
                    headers=hdr,
                    json={
                        "canvas_id": canvas_id,
                        "version": canvas_ver,
                        "candidate": False,
                        "node_id": "dedup",
                        "port": "output",
                        "category": "auto",
                        "page": 1,
                        "page_size": 2,
                        "parameters": {"min_price": 50},
                    },
                )
                assert p1_fresh.status_code == 200, p1_fresh.text
                assert p1_fresh.json()["total"] == 5
                assert p1_fresh.json()["snapshot_token"] != snap_token

                # 6. 草稿模式（candidate=True）标准化核查：同一令牌下切换 modified / unmatched
                draft_def = {
                    "schema_version": 2,
                    "nodes": [
                        {
                            "id": "src",
                            "type": "dataset",
                            "config_version": 1,
                            "config": {"dataset_id": ds_id},
                        },
                        {
                            "id": "std",
                            "type": "standardize",
                            "config_version": 1,
                            "config": {
                                "column": "brand",
                                "rules": [{"kind": "exact_map", "mapping": {"华为": "Huawei"}}],
                            },
                        },
                    ],
                    "edges": [
                        {
                            "id": "e_std",
                            "source": "src",
                            "source_port": "output",
                            "target": "std",
                            "target_port": "main",
                            "ordinal": 0,
                        }
                    ],
                }
                d_mod = client.post(
                    "/api/v1/tenant/analysis/canvases/inspect-node-diff",
                    headers=hdr,
                    json={
                        "candidate": True,
                        "draft": {
                            "canvas_id": canvas_id,
                            "version": canvas_ver,
                            "dataset_versions": {ds_id: 2},
                            "definition": draft_def,
                            "parameters": [],
                        },
                        "node_id": "std",
                        "port": "output",
                        "category": "modified",
                        "page": 1,
                        "page_size": 20,
                    },
                )
                assert d_mod.status_code == 200, d_mod.text
                d_tok = d_mod.json()["snapshot_token"]
                assert d_mod.json()["total"] == 4
                assert d_mod.json()["rows"][0]["changes"][0] == {
                    "column": "brand",
                    "before": "华为",
                    "after": "Huawei",
                }
                d_unm = client.post(
                    "/api/v1/tenant/analysis/canvases/inspect-node-diff",
                    headers=hdr,
                    json={
                        "candidate": True,
                        "draft": {
                            "canvas_id": canvas_id,
                            "version": canvas_ver,
                            "dataset_versions": {ds_id: 2},
                            "definition": draft_def,
                            "parameters": [],
                        },
                        "node_id": "std",
                        "port": "output",
                        "category": "unmatched",
                        "page": 1,
                        "page_size": 20,
                        "expected_snapshot_token": d_tok,
                    },
                )
                assert d_unm.status_code == 200, d_unm.text
                assert d_unm.json()["total"] == 3

                # 7. 受限数据源（按 business_key 限行仅华东）：只返回授权行，绝不暴露华南行
                me_emp_id = str(client.get("/api/v1/session/me", headers=hdr).json()["employee"]["employee_id"])
                pol_r = client.put(
                    f"/api/v1/tenant/analysis/datasets/{ds_id}/policies",
                    headers=hdr,
                    json={
                        "version": 2,
                        "policies": [
                            {
                                "effect": "allow",
                                "grantee_type": "employee",
                                "grantee_id": me_emp_id,
                                "row_scope_mode": "business_key",
                                "row_scope_config": {"filters": [{"column": "region", "values": ["华东"]}]},
                                "allowed_operations": ["read", "run"],
                                "model_access_level": "schema",
                            }
                        ],
                    },
                )
                assert pol_r.status_code == 200, pol_r.text

                r_scoped = client.post(
                    "/api/v1/tenant/analysis/canvases/inspect-node-diff",
                    headers=hdr,
                    json={
                        "canvas_id": canvas_id,
                        "version": canvas_ver,
                        "candidate": False,
                        "node_id": "dedup",
                        "port": "output",
                        "category": "auto",
                        "page": 1,
                        "page_size": 20,
                        "parameters": {"min_price": 50},
                    },
                )
                assert r_scoped.status_code == 200, r_scoped.text
                sb = r_scoped.json()
                assert sb["total"] == 3  # 仅华东 4 行 C1 去重移除 3 行；华南不可见
                assert all(r["values"]["region"] == "华东" for r in sb["rows"])
                assert isinstance(sb["snapshot_token"], str)
                assert len(sb["snapshot_token"]) == 64

                # 8. 涉人数据集（employees）：必须 protected_blocked=True、零行且不签发 snapshot_token
                emp_ds_r = client.post(
                    "/api/v1/tenant/analysis/datasets",
                    headers=hdr,
                    json={
                        "name": "BL013涉人员工集",
                        "definition": {"kind": "employees"},
                    },
                )
                assert emp_ds_r.status_code == 200, emp_ds_r.text
                emp_ds_id = str(emp_ds_r.json()["id"])

                emp_canvas_r = client.post(
                    "/api/v1/tenant/analysis/canvases",
                    headers=hdr,
                    json={
                        "name": "BL013涉人画布",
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
                    },
                )
                assert emp_canvas_r.status_code == 200, emp_canvas_r.text
                emp_cid = str(emp_canvas_r.json()["id"])
                emp_cver = int(emp_canvas_r.json()["version"])

                r_person = client.post(
                    "/api/v1/tenant/analysis/canvases/inspect-node-diff",
                    headers=hdr,
                    json={
                        "canvas_id": emp_cid,
                        "version": emp_cver,
                        "candidate": False,
                        "node_id": "src",
                        "port": "output",
                    },
                )
                assert r_person.status_code == 200, r_person.text
                pb = r_person.json()
                assert pb["protected_blocked"] is True
                assert pb["rows"] == []
                assert pb["counts"] == {}
                assert pb["snapshot_token"] is None
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))
