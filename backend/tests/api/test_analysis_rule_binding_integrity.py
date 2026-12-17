"""第 2 项回归测试：StandardizeNode 规则集版本引用与实际计算规则一致性后端核验。"""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine, update
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

from app.core.errors import ErrorCode
from app.core.secret_box import generate_encryption_key
from app.core.settings import AppEnv, FileDeliveryMode, Settings
from app.db.tenant.analysis import AnalysisCanvas
from app.main import create_app
from app.tenancy import dispose_all_tenant_engines
from tests.api.test_analysis_phase2_routes_api import _login, _upload_csv_dataset
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import build_golden_sample, cleanup_golden_sample


def test_standardize_rule_binding_must_match_referenced_version_across_save_preview_execute_export_derived(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """声称引用规则集 v1 却携带 v2 或篡改规则时，保存、草稿预览、运行、导出与存派生均须 Fail-Fast 拒绝。"""
    storage_root = tmp_path / "rule_binding_files"
    storage_root.mkdir()

    with temporary_platform_database(platform_admin_url) as (_db_name, platform_url):
        sample = asyncio.run(build_golden_sample(platform_url))
        try:
            settings = Settings(
                app_env=AppEnv.TEST,
                platform_database_url=SecretStr(platform_url),
                migration_database_url=SecretStr(platform_url),
                token_signing_key=SecretStr(secrets.token_hex(32)),
                config_encryption_key=SecretStr(generate_encryption_key()),
                file_storage_root=storage_root,
                file_delivery_mode=FileDeliveryMode.DIRECT,
            )
            app = create_app(settings=settings)
            tenant_a = sample.tenants["A"]
            tenant_a_id = str(tenant_a.tenant_id)
            tenant_a_url = str(make_url(platform_url).set(database=tenant_a.database_name))

            with TestClient(app) as client:
                admin_h = _login(client, username=tenant_a.initial_admin_username, tenant_id=tenant_a_id)

                csv_text = "channel,month,revenue\nTMall,2026-01,100\nTmall_VIP,2026-01,50\nJD,2026-01,200\n"
                ds_obj: dict[str, Any] = _upload_csv_dataset(client, admin_h, name="规则核验销售表", csv_text=csv_text)
                ds_id = str(ds_obj["id"])
                ds_ver = int(ds_obj["version"])

                # 创建规则集 v1 并发布 v2
                r1 = client.post(
                    "/api/v1/tenant/analysis/rules",
                    headers=admin_h,
                    json={
                        "name": "渠道口径规则集",
                        "rule_kind": "value_mapping",
                        "change_note": "v1 仅归并 TMall",
                        "rules": [{"rule_id": "r_tmall", "source": "TMall", "target": "天猫"}],
                    },
                )
                assert r1.status_code == 200, r1.text
                rule_set_id = str(r1.json()["id"])

                r2 = client.post(
                    f"/api/v1/tenant/analysis/rules/{rule_set_id}/versions",
                    headers=admin_h,
                    json={
                        "expected_version": 1,
                        "change_note": "v2 合并 Tmall_VIP 并新增 JD",
                        "rules": [
                            {"rule_id": "r_tmall", "sources": ["TMall", "Tmall_VIP"], "target": "天猫"},
                            {"rule_id": "r_jd", "source": "JD", "target": "京东"},
                        ],
                    },
                )
                assert r2.status_code == 200, r2.text

                def _plan(
                    ver: int | None,
                    rules: Sequence[Mapping[str, Any]],
                    rs_id: str | None = rule_set_id,
                ) -> dict[str, object]:
                    cfg: dict[str, object] = {"column": "channel", "rules": list(rules)}
                    if rs_id is not None:
                        cfg["rule_set_id"] = rs_id
                    if ver is not None:
                        cfg["rule_version"] = ver
                    return {
                        "schema_version": 2,
                        "nodes": [
                            {"id": "src", "type": "dataset", "config_version": 1, "config": {"dataset_id": ds_id}},
                            {"id": "std", "type": "standardize", "config_version": 1, "config": cfg},
                        ],
                        "edges": [
                            {
                                "id": "e1",
                                "source": "src",
                                "source_port": "output",
                                "target": "std",
                                "target_port": "main",
                                "ordinal": 0,
                            }
                        ],
                    }

                v1_rules = [{"kind": "exact_map", "mapping": {"TMall": "天猫"}}]
                v2_rules = [{"kind": "exact_map", "mapping": {"TMall": "天猫", "Tmall_VIP": "天猫", "JD": "京东"}}]

                # 1. 保存画布：引用 v1 却提交 v2 规则 -> 必须 422 拒绝
                bad_save = client.post(
                    "/api/v1/tenant/analysis/canvases",
                    headers=admin_h,
                    json={"name": "伪造版本画布", "definition": _plan(1, v2_rules)},
                )
                assert bad_save.status_code == 422, bad_save.text
                assert bad_save.json()["code"] == ErrorCode.VALIDATION_FAILED.value

                # 2. 保存画布：引用不存在的版本 v9 -> 必须 422 拒绝
                bad_ver_save = client.post(
                    "/api/v1/tenant/analysis/canvases",
                    headers=admin_h,
                    json={"name": "不存在版本画布", "definition": _plan(9, v1_rules)},
                )
                assert bad_ver_save.status_code == 422, bad_ver_save.text

                # 3. 保存画布：绑定 rule_set_id 但未指定 rule_version -> 必须 422 拒绝
                missing_ver_save = client.post(
                    "/api/v1/tenant/analysis/canvases",
                    headers=admin_h,
                    json={"name": "缺版本号画布", "definition": _plan(None, v1_rules)},
                )
                assert missing_ver_save.status_code == 422, missing_ver_save.text

                # 4. 草稿预览：引用 v1 却提交 v2 规则 -> 必须 422 拒绝
                bad_preview = client.post(
                    "/api/v1/tenant/analysis/draft/preview",
                    headers=admin_h,
                    json={
                        "definition": _plan(1, v2_rules),
                        "dataset_versions": {ds_id: ds_ver},
                        "node_id": "std",
                        "port": "output",
                        "run_id": str(uuid4()),
                    },
                )
                assert bad_preview.status_code == 422, bad_preview.text

                # 5. 合法保存与运行 v1
                ok_save = client.post(
                    "/api/v1/tenant/analysis/canvases",
                    headers=admin_h,
                    json={"name": "合法v1画布", "definition": _plan(1, v1_rules)},
                )
                assert ok_save.status_code == 200, ok_save.text
                canvas_id = str(ok_save.json()["id"])

                ok_exec = client.post(
                    f"/api/v1/tenant/analysis/canvases/{canvas_id}/execute",
                    headers=admin_h,
                    json={"version": 1},
                )
                assert ok_exec.status_code == 200, ok_exec.text
                std_rows = next(n for n in ok_exec.json()["nodes"] if n["node_id"] == "std")["rows"]
                assert [r["channel"] for r in std_rows] == ["天猫", "Tmall_VIP", "JD"]

                # 6. 模拟历史脏画布定义（声称 v1 但实际存 v2 规则）：运行、导出、存派生均须 422 拦截，不得产出失真证据
                sync_engine = create_engine(tenant_a_url, poolclass=NullPool)
                try:
                    with sync_engine.begin() as conn:
                        conn.execute(
                            update(AnalysisCanvas)
                            .where(AnalysisCanvas.id == UUID(canvas_id))
                            .values(definition=_plan(1, v2_rules))
                        )
                finally:
                    sync_engine.dispose()

                tampered_exec = client.post(
                    f"/api/v1/tenant/analysis/canvases/{canvas_id}/execute",
                    headers=admin_h,
                    json={"version": 1},
                )
                assert tampered_exec.status_code == 422, tampered_exec.text

                tampered_export = client.post(
                    f"/api/v1/tenant/analysis/canvases/{canvas_id}/exports",
                    headers=admin_h,
                    json={"version": 1, "node_id": "std", "port": "output", "export_format": "csv"},
                )
                assert tampered_export.status_code == 422, tampered_export.text

                tampered_derived = client.post(
                    "/api/v1/tenant/analysis/derived-datasets",
                    headers=admin_h,
                    json={
                        "name": "失真派生集",
                        "canvas_id": canvas_id,
                        "canvas_version": 1,
                        "node_id": "std",
                        "port": "output",
                    },
                )
                assert tampered_derived.status_code == 422, tampered_derived.text

                # 7. BL-001 回归：相邻 exact_map 覆盖绕过必须 422 拒绝（v1=[TMall->天猫]）
                adjacent_bypass_rules = [
                    {"kind": "exact_map", "mapping": {"TMall": "恶意篡改"}, "case_sensitive": True},
                    {"kind": "exact_map", "mapping": {"TMall": "天猫"}, "case_sensitive": True},
                ]
                bypass_save = client.post(
                    "/api/v1/tenant/analysis/canvases",
                    headers=admin_h,
                    json={"name": "相邻覆盖绕过画布", "definition": _plan(1, adjacent_bypass_rules)},
                )
                assert bypass_save.status_code == 422, bypass_save.text
                assert bypass_save.json()["code"] == ErrorCode.VALIDATION_FAILED.value

                bypass_preview = client.post(
                    "/api/v1/tenant/analysis/draft/preview",
                    headers=admin_h,
                    json={
                        "definition": _plan(1, adjacent_bypass_rules),
                        "dataset_versions": {ds_id: ds_ver},
                        "node_id": "std",
                        "port": "output",
                        "run_id": str(uuid4()),
                    },
                )
                assert bypass_preview.status_code == 422, bypass_preview.text

                # 8. BL-002 回归：同规则集多版本（v2 与 v1）+ 子流程内嵌第二条规则集，
                # 在执行证据、版本历史、差异对比、派生血缘与规则影响面全部无损保留
                r_extra = client.post(
                    "/api/v1/tenant/analysis/rules",
                    headers=admin_h,
                    json={
                        "name": "子流程清洗规则集",
                        "rule_kind": "value_mapping",
                        "change_note": "v1 映射 JD",
                        "rules": [{"rule_id": "r_jd_sf", "source": "JD", "target": "京东商城"}],
                    },
                )
                assert r_extra.status_code == 200, r_extra.text
                subflow_rule_set_id = str(r_extra.json()["id"])

                # 创建真实子流程并嵌入画布，避免未注册随机 UUID 触发常量防护，同时验证子流程规则版本绑定
                sf_create = client.post(
                    "/api/v1/tenant/analysis/subflows",
                    headers=admin_h,
                    json={
                        "name": "内嵌规则子流程",
                        "input_ports": [{"name": "in_main", "label": "主输入", "node_id": "sf_std", "port": "main"}],
                        "output_ports": [
                            {"name": "out_main", "label": "主输出", "node_id": "sf_std", "port": "output"}
                        ],
                        "parameters": [],
                        "definition": {
                            "nodes": [
                                {
                                    "id": "sf_std",
                                    "type": "standardize",
                                    "config_version": 1,
                                    "config": {
                                        "column": "channel",
                                        "rule_set_id": subflow_rule_set_id,
                                        "rule_version": 1,
                                        "rules": [
                                            {
                                                "kind": "exact_map",
                                                "mapping": {"JD": "京东商城"},
                                                "case_sensitive": True,
                                            }
                                        ],
                                    },
                                }
                            ],
                            "edges": [],
                            "positions": {},
                        },
                    },
                )
                assert sf_create.status_code == 200, sf_create.text
                subflow_id = str(sf_create.json()["id"])

                multi_plan = {
                    "schema_version": 2,
                    "nodes": [
                        {"id": "src", "type": "dataset", "config_version": 1, "config": {"dataset_id": ds_id}},
                        {
                            "id": "std_v2",
                            "type": "standardize",
                            "config_version": 1,
                            "config": {
                                "column": "channel",
                                "rule_set_id": rule_set_id,
                                "rule_version": 2,
                                "rules": v2_rules,
                            },
                        },
                        {
                            "id": "std_v1",
                            "type": "standardize",
                            "config_version": 1,
                            "config": {
                                "column": "channel",
                                "rule_set_id": rule_set_id,
                                "rule_version": 1,
                                "rules": v1_rules,
                            },
                        },
                        {
                            "id": "sf_step",
                            "type": "subflow",
                            "config_version": 1,
                            "config": {
                                "subflow_id": subflow_id,
                                "subflow_version": 1,
                                "subflow_name": "内嵌规则子流程",
                                "steps": [
                                    {
                                        "id": "sf_std",
                                        "type": "standardize",
                                        "config_version": 1,
                                        "config": {
                                            "column": "channel",
                                            "rule_set_id": subflow_rule_set_id,
                                            "rule_version": 1,
                                            "rules": [
                                                {
                                                    "kind": "exact_map",
                                                    "mapping": {"JD": "京东商城"},
                                                    "case_sensitive": True,
                                                }
                                            ],
                                        },
                                    }
                                ],
                            },
                        },
                    ],
                    "edges": [
                        {
                            "id": "me1",
                            "source": "src",
                            "source_port": "output",
                            "target": "std_v2",
                            "target_port": "main",
                            "ordinal": 0,
                        },
                        {
                            "id": "me2",
                            "source": "std_v2",
                            "source_port": "output",
                            "target": "std_v1",
                            "target_port": "main",
                            "ordinal": 0,
                        },
                        {
                            "id": "me3",
                            "source": "std_v1",
                            "source_port": "output",
                            "target": "sf_step",
                            "target_port": "main",
                            "ordinal": 0,
                        },
                    ],
                }
                multi_save = client.post(
                    "/api/v1/tenant/analysis/canvases",
                    headers=admin_h,
                    json={"name": "多版本规则与子流程画布", "definition": multi_plan},
                )
                assert multi_save.status_code == 200, multi_save.text
                multi_canvas_id = str(multi_save.json()["id"])

                expected_multi_rules = {
                    rule_set_id: [1, 2],
                    subflow_rule_set_id: [1],
                }
                multi_exec = client.post(
                    f"/api/v1/tenant/analysis/canvases/{multi_canvas_id}/execute",
                    headers=admin_h,
                    json={"version": 1},
                )
                assert multi_exec.status_code == 200, multi_exec.text
                sf_node_res = next(n for n in multi_exec.json()["nodes"] if n["node_id"] == "sf_step")
                assert sf_node_res["node_evidence"]["rule_versions"] == expected_multi_rules

                vers_r = client.get(
                    f"/api/v1/tenant/analysis/canvases/{multi_canvas_id}/versions",
                    headers=admin_h,
                )
                assert vers_r.status_code == 200, vers_r.text
                assert vers_r.json()["items"][0]["rule_versions"] == expected_multi_rules

                derived_r = client.post(
                    "/api/v1/tenant/analysis/derived-datasets",
                    headers=admin_h,
                    json={
                        "name": "多版本规则派生集",
                        "canvas_id": multi_canvas_id,
                        "canvas_version": 1,
                        "node_id": "sf_step",
                        "port": "output",
                    },
                )
                assert derived_r.status_code == 200, derived_r.text
                derived_id = str(derived_r.json()["id"])

                lineage_r = client.get(
                    f"/api/v1/tenant/analysis/datasets/{derived_id}/lineage",
                    headers=admin_h,
                )
                assert lineage_r.status_code == 200, lineage_r.text
                assert lineage_r.json()["rule_versions"] == expected_multi_rules

                impact_primary = client.get(
                    f"/api/v1/tenant/analysis/rules/{rule_set_id}/impact",
                    headers=admin_h,
                )
                assert impact_primary.status_code == 200, impact_primary.text
                multi_cv_impact = next(c for c in impact_primary.json()["canvases"] if c["asset_id"] == multi_canvas_id)
                assert multi_cv_impact["referenced_versions"] == [1, 2]
                multi_der_impact = next(
                    d for d in impact_primary.json()["derived_datasets"] if d["asset_id"] == derived_id
                )
                assert multi_der_impact["referenced_versions"] == [1, 2]

                impact_sub = client.get(
                    f"/api/v1/tenant/analysis/rules/{subflow_rule_set_id}/impact",
                    headers=admin_h,
                )
                assert impact_sub.status_code == 200, impact_sub.text
                assert any(c["asset_id"] == multi_canvas_id for c in impact_sub.json()["canvases"])
                assert any(d["asset_id"] == derived_id for d in impact_sub.json()["derived_datasets"])

                # 升版画布（移除 v1 节点），验证版本差异对比展示 from_versions=[1, 2] -> to_versions=[2]
                v2_only_plan = {
                    "schema_version": 2,
                    "nodes": [
                        {"id": "src", "type": "dataset", "config_version": 1, "config": {"dataset_id": ds_id}},
                        {
                            "id": "std_v2",
                            "type": "standardize",
                            "config_version": 1,
                            "config": {
                                "column": "channel",
                                "rule_set_id": rule_set_id,
                                "rule_version": 2,
                                "rules": v2_rules,
                            },
                        },
                    ],
                    "edges": [
                        {
                            "id": "me1",
                            "source": "src",
                            "source_port": "output",
                            "target": "std_v2",
                            "target_port": "main",
                            "ordinal": 0,
                        }
                    ],
                }
                upd_r = client.post(
                    "/api/v1/tenant/analysis/canvases",
                    headers=admin_h,
                    json={
                        "id": multi_canvas_id,
                        "version": 1,
                        "name": "多版本规则与子流程画布",
                        "definition": v2_only_plan,
                    },
                )
                assert upd_r.status_code == 200, upd_r.text

                diff_r = client.get(
                    f"/api/v1/tenant/analysis/canvases/{multi_canvas_id}/versions/diff",
                    headers=admin_h,
                    params={"from_version": 1, "to_version": 2},
                )
                assert diff_r.status_code == 200, diff_r.text
                diff_by_rs = {item["rule_set_id"]: item for item in diff_r.json()["rule_version_changes"]}
                assert diff_by_rs[rule_set_id] == {
                    "rule_set_id": rule_set_id,
                    "change_type": "modified",
                    "from_versions": [1, 2],
                    "to_versions": [2],
                }
                assert diff_by_rs[subflow_rule_set_id] == {
                    "rule_set_id": subflow_rule_set_id,
                    "change_type": "removed",
                    "from_versions": [1],
                    "to_versions": [],
                }
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))
