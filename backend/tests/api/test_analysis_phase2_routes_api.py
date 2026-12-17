"""第二阶段专业成果全链路 HTTP 路由端到端集成测试（P2-02/P2-03/P2-04，#337/#338/#339）。

覆盖真实 FastAPI HTTP 路由与真实 PG18 租户库闭环：
1. 版本化规则库 CRUD、v1 -> v2 发布/差异/影响面，以及 StandardizeNode 升级规则前后确定性数值变化；
2. 画布自动快照、版本列表/差异/安全回滚，以及子流程内嵌 Python 在 /subflows、/canvases、/draft 全入口 422 阻断；
3. 子流程 CRUD 与 WindowStatsNode + SubflowNode 真实画布执行；
4. 显式派生数据集创建/刷新/血缘影响面、下游画布经 DatasetNode 消费，以及上游撤权实时阻断（403）；
5. 扩展可复核导出（json/parquet/html/md/canvas_json）端到端生成与下载校验；
6. 多画布仪表盘 CRUD 与 /query 实时执行（含无权卡片 status=denied 零泄露隔离）；
7. 动态渲染、静态封版发布（源数据变更后零漂移）、快照多格式导出与撤权实时拦截（403）。
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import secrets
import threading
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Protocol
from uuid import UUID

import polars as pl
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine, func, select, update
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

from app.core.secret_box import generate_encryption_key
from app.core.settings import AppEnv, FileDeliveryMode, Settings
from app.db.tenant.analysis import (
    AnalysisDataset,
    AnalysisDerivedSnapshot,
    AnalysisExport,
    AnalysisFileBatch,
    AnalysisReportSnapshot,
)
from app.db.tenant.audit import TenantAuditEvent
from app.main import create_app
from app.modules.analysis import derived_service as analysis_derived_service
from app.modules.analysis import export_service as analysis_export_service
from app.modules.analysis import reports_service as analysis_reports_service
from app.tenancy import dispose_all_tenant_engines
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import (
    GOLDEN_ACCOUNT_PASSWORD,
    build_golden_sample,
    cleanup_golden_sample,
)


def _auth_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "X-Requested-With": "XMLHttpRequest"}


def _login(client: TestClient, *, username: str, tenant_id: str) -> dict[str, str]:
    client.cookies.clear()
    login_r = client.post(
        "/api/v1/session/login",
        json={"login": username, "password": GOLDEN_ACCOUNT_PASSWORD},
    )
    assert login_r.status_code == 200, login_r.text
    token = login_r.json()["access_token"]
    enter_r = client.post(
        "/api/v1/session/tenant",
        headers=_auth_headers(token),
        json={"tenant_id": tenant_id},
    )
    assert enter_r.status_code == 200, enter_r.text
    return _auth_headers(str(enter_r.json()["access_token"]))


def _upload_csv_dataset(
    client: TestClient,
    headers: dict[str, str],
    *,
    name: str,
    csv_text: str,
    project_id: str | None = None,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "name": name,
        "original_filename": f"{name}.csv",
        "batch_label": "首批导入",
        "xlsx": base64.b64encode(csv_text.encode("utf-8")).decode("ascii"),
        "sheet": "CSV",
        "file_format": "csv",
        "selected_columns": [
            {"index": 1, "name": "channel", "kind": "dimension"},
            {"index": 2, "name": "month", "kind": "dimension"},
            {"index": 3, "name": "revenue", "kind": "measure"},
        ],
    }
    if project_id is not None:
        payload["project_id"] = project_id
    resp = client.post("/api/v1/tenant/analysis/datasets/file", headers=headers, json=payload)
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_phase2_all_routes_end_to_end_lifecycle_and_security_gates(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    storage_root = tmp_path / "phase2_routes_files"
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
            app_instance = create_app(settings=settings)
            tenant_a = sample.tenants["A"]
            tenant_id_str = str(tenant_a.tenant_id)
            bob_acc = sample.accounts["李华"]
            bob_emp_id = str(bob_acc.employee_ids_by_tenant["A"])
            with TestClient(app_instance) as client:
                admin_h = _login(client, username=tenant_a.initial_admin_username, tenant_id=tenant_id_str)
                me_r = client.get("/api/v1/session/me", headers=admin_h)
                assert me_r.status_code == 200, me_r.text
                admin_emp_id = str(me_r.json()["employee"]["employee_id"])

                # 给李华授予画布与数据集基础读写执行权限，用于测试多画布仪表盘卡片权限隔离
                role_resp = client.post(
                    "/api/v1/tenant/roles",
                    headers=admin_h,
                    json={
                        "code": "p2_analyst_role",
                        "name": "二期分析师角色",
                        "description": "画布与数据集读写执行",
                        "permission_codes": [
                            "analysis:dataset:read",
                            "analysis:canvas:read",
                            "analysis:canvas:execute",
                        ],
                        "data_scope": {"type": "all"},
                    },
                )
                assert role_resp.status_code in (200, 201), role_resp.text
                role_id = role_resp.json()["role_id"]
                assign_resp = client.post(
                    "/api/v1/tenant/roles/assignments",
                    headers=admin_h,
                    json={
                        "employee_id": bob_emp_id,
                        "role_id": role_id,
                        "department_id": str(next(iter(tenant_a.departments.values()))),
                    },
                )
                assert assign_resp.status_code in (200, 201), assign_resp.text

                # 0. 创建分析项目（管理员 owner，李华 analyst）
                proj_r = client.post(
                    "/api/v1/tenant/analysis/projects",
                    headers=admin_h,
                    json={
                        "name": "华东市场分析二期项目",
                        "members": [{"grantee_type": "employee", "grantee_id": bob_emp_id, "role": "analyst"}],
                    },
                )
                assert proj_r.status_code == 200, proj_r.text
                project_id = proj_r.json()["id"]

                # 1. 上传主市场表与私有敏感表（仅管理员有权读私有表）
                ds_main = _upload_csv_dataset(
                    client,
                    admin_h,
                    name="华东渠道营收",
                    csv_text="channel,month,revenue\nTMall,2026-01,100\nTmall_VIP,2026-01,50\nJD,2026-01,200\nTMall,2026-02,160\nJD,2026-02,240\n",
                    project_id=project_id,
                )
                ds_main_id = str(ds_main["id"])
                ds_secret = _upload_csv_dataset(
                    client,
                    admin_h,
                    name="高管机密预算",
                    csv_text="channel,month,revenue\nVIP,2026-01,999999\n",
                    project_id=project_id,
                )
                ds_secret_id = str(ds_secret["id"])

                # 授予管理员（全部操作）与李华（仅 ds_main 的 read/run）
                pol_main = client.put(
                    f"/api/v1/tenant/analysis/datasets/{ds_main_id}/policies",
                    headers=admin_h,
                    json={
                        "version": 1,
                        "policies": [
                            {
                                "grantee_type": "employee",
                                "grantee_id": admin_emp_id,
                                "project_id": project_id,
                                "effect": "allow",
                                "row_scope_mode": "all_rows",
                                "allowed_operations": ["read", "run", "edit", "combine", "code", "export"],
                                "model_access_level": "none",
                            },
                            {
                                "grantee_type": "employee",
                                "grantee_id": bob_emp_id,
                                "project_id": project_id,
                                "effect": "allow",
                                "row_scope_mode": "all_rows",
                                "allowed_operations": ["read", "run"],
                                "model_access_level": "none",
                            },
                        ],
                    },
                )
                assert pol_main.status_code == 200, pol_main.text

                # 2. 版本化规则库：创建 v1 -> 发布 v2 -> 差异对比
                rule_r1 = client.post(
                    "/api/v1/tenant/analysis/rules",
                    headers=admin_h,
                    json={
                        "name": "渠道名称标准化",
                        "project_id": project_id,
                        "rule_kind": "value_mapping",
                        "change_note": "v1 仅归一化 TMall",
                        "rules": [
                            {"rule_id": "r_tmall", "source": "TMall", "target": "天猫"},
                        ],
                    },
                )
                assert rule_r1.status_code == 200, rule_r1.text
                rule_set_id = rule_r1.json()["id"]

                rule_r2 = client.post(
                    f"/api/v1/tenant/analysis/rules/{rule_set_id}/versions",
                    headers=admin_h,
                    json={
                        "expected_version": 1,
                        "change_note": "v2 将 Tmall_VIP 归并入天猫",
                        "rules": [
                            {"rule_id": "r_tmall", "sources": ["TMall", "Tmall_VIP"], "target": "天猫"},
                            {"rule_id": "r_jd", "source": "JD", "target": "京东"},
                        ],
                    },
                )
                assert rule_r2.status_code == 200, rule_r2.text
                assert rule_r2.json()["latest_version"] == 2

                rule_diff = client.get(
                    f"/api/v1/tenant/analysis/rules/{rule_set_id}/diff",
                    headers=admin_h,
                    params={"from_version": 1, "to_version": 2},
                )
                assert rule_diff.status_code == 200, rule_diff.text
                diff_body = rule_diff.json()
                assert diff_body["rules_sha256_equal"] is False
                assert len(diff_body["added"]) == 1
                assert len(diff_body["modified"]) == 1

                # 3. 子流程安全边界：严禁内嵌 Python（/subflows、/canvases、/draft 全入口 422 阻断）
                bad_sf = client.post(
                    "/api/v1/tenant/analysis/subflows",
                    headers=admin_h,
                    json={
                        "name": "非法含代码子流程",
                        "project_id": project_id,
                        "input_ports": [{"name": "in_main", "label": "输入", "node_id": "py_in", "port": "main"}],
                        "output_ports": [{"name": "out_main", "label": "输出", "node_id": "py_in", "port": "output"}],
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "py_in",
                                    "type": "python",
                                    "config_version": 1,
                                    "config": {"code": "result = df", "code_source": "user"},
                                }
                            ],
                            "edges": [],
                        },
                    },
                )
                assert bad_sf.status_code == 422, bad_sf.text

                bad_canvas_sf = client.post(
                    "/api/v1/tenant/analysis/canvases",
                    headers=admin_h,
                    json={
                        "name": "非法嵌套代码画布",
                        "project_id": project_id,
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "src",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": ds_main_id},
                                },
                                {
                                    "id": "sf_bad",
                                    "type": "subflow",
                                    "config_version": 1,
                                    "config": {
                                        "subflow_id": str(UUID(int=99)),
                                        "subflow_version": 1,
                                        "subflow_name": "内嵌代码",
                                        "steps": [
                                            {
                                                "id": "py_nested",
                                                "type": "python",
                                                "config_version": 1,
                                                "config": {"code": "result = df", "code_source": "user"},
                                            }
                                        ],
                                        "edges": [],
                                    },
                                },
                            ],
                            "edges": [
                                {
                                    "id": "e1",
                                    "source": "src",
                                    "source_port": "output",
                                    "target": "sf_bad",
                                    "target_port": "main",
                                    "ordinal": 0,
                                }
                            ],
                        },
                    },
                )
                assert bad_canvas_sf.status_code == 422, bad_canvas_sf.text

                # 合法子流程 CRUD
                sf_r = client.post(
                    "/api/v1/tenant/analysis/subflows",
                    headers=admin_h,
                    json={
                        "name": "渠道文本去空清洗子流程",
                        "project_id": project_id,
                        "input_ports": [{"name": "in_main", "label": "输入", "node_id": "c1", "port": "main"}],
                        "output_ports": [{"name": "out_main", "label": "输出", "node_id": "c1", "port": "output"}],
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "c1",
                                    "type": "clean",
                                    "config_version": 1,
                                    "config": {
                                        "action": "regex_replace",
                                        "column": "channel",
                                        "pattern": r"^\s+|\s+$",
                                        "replacement": "",
                                    },
                                }
                            ],
                            "edges": [],
                        },
                    },
                )
                assert sf_r.status_code == 200, sf_r.text
                subflow_id = sf_r.json()["id"]
                assert client.get(f"/api/v1/tenant/analysis/subflows/{subflow_id}", headers=admin_h).status_code == 200

                # 4. 画布：StandardizeNode (规则 v1 -> v2 数值差异) + WindowStatsNode + SubflowNode + 自动历史版本与回滚
                def _build_channel_plan(rule_ver: int, rules_list: list[dict[str, object]]) -> dict[str, object]:
                    return {
                        "schema_version": 2,
                        "nodes": [
                            {
                                "id": "src",
                                "type": "dataset",
                                "config_version": 1,
                                "config": {"dataset_id": ds_main_id},
                            },
                            {
                                "id": "sf1",
                                "type": "subflow",
                                "config_version": 1,
                                "config": {
                                    "subflow_id": subflow_id,
                                    "subflow_version": 1,
                                    "subflow_name": "渠道去空",
                                    "steps": [
                                        {
                                            "id": "c_step",
                                            "type": "clean",
                                            "config_version": 1,
                                            "config": {
                                                "action": "regex_replace",
                                                "column": "channel",
                                                "pattern": r"^\s+|\s+$",
                                                "replacement": "",
                                            },
                                        }
                                    ],
                                    "edges": [],
                                },
                            },
                            {
                                "id": "std1",
                                "type": "standardize",
                                "config_version": 1,
                                "config": {
                                    "column": "channel",
                                    "rule_set_id": rule_set_id,
                                    "rule_version": rule_ver,
                                    "rules": rules_list,
                                },
                            },
                            {
                                "id": "agg1",
                                "type": "aggregate",
                                "config_version": 1,
                                "config": {
                                    "groups": ["channel"],
                                    "measures": [{"op": "sum", "column": "revenue", "alias": "total_revenue"}],
                                },
                            },
                            {
                                "id": "win1",
                                "type": "window_stats",
                                "config_version": 1,
                                "config": {
                                    "metric": "market_share",
                                    "value_column": "total_revenue",
                                    "order_by": "total_revenue",
                                    "descending": True,
                                    "output_column": "share_ratio",
                                },
                            },
                        ],
                        "edges": [
                            {
                                "id": "e1",
                                "source": "src",
                                "source_port": "output",
                                "target": "sf1",
                                "target_port": "main",
                                "ordinal": 0,
                            },
                            {
                                "id": "e2",
                                "source": "sf1",
                                "source_port": "output",
                                "target": "std1",
                                "target_port": "main",
                                "ordinal": 0,
                            },
                            {
                                "id": "e3",
                                "source": "std1",
                                "source_port": "output",
                                "target": "agg1",
                                "target_port": "main",
                                "ordinal": 0,
                            },
                            {
                                "id": "e4",
                                "source": "agg1",
                                "source_port": "output",
                                "target": "win1",
                                "target_port": "main",
                                "ordinal": 0,
                            },
                        ],
                    }

                c_v1_r = client.post(
                    "/api/v1/tenant/analysis/canvases",
                    headers=admin_h,
                    json={
                        "name": "渠道标准化与份额画布",
                        "project_id": project_id,
                        "note": "初始采用规则 v1",
                        "definition": _build_channel_plan(
                            1,
                            [{"kind": "exact_map", "mapping": {"TMall": "天猫"}}],
                        ),
                    },
                )
                assert c_v1_r.status_code == 200, c_v1_r.text
                canvas_id = c_v1_r.json()["id"]

                exec_v1 = client.post(
                    f"/api/v1/tenant/analysis/canvases/{canvas_id}/execute",
                    headers=admin_h,
                    json={"version": 1},
                )
                assert exec_v1.status_code == 200, exec_v1.text
                rows_v1 = {
                    r["channel"]: r["total_revenue"]
                    for r in next(n for n in exec_v1.json()["nodes"] if n["node_id"] == "win1")["rows"]
                }
                assert rows_v1["天猫"] == 260  # 100 + 160（不含 Tmall_VIP 50）
                assert rows_v1["Tmall_VIP"] == 50

                # 升级至规则 v2 保存画布 v2，证明同一数据下数值确定性变化
                c_v2_r = client.post(
                    "/api/v1/tenant/analysis/canvases",
                    headers=admin_h,
                    json={
                        "id": canvas_id,
                        "version": 1,
                        "name": "渠道标准化与份额画布",
                        "project_id": project_id,
                        "note": "升级至规则 v2",
                        "definition": _build_channel_plan(
                            2,
                            [
                                {
                                    "kind": "exact_map",
                                    "mapping": {"TMall": "天猫", "Tmall_VIP": "天猫", "JD": "京东"},
                                }
                            ],
                        ),
                    },
                )
                assert c_v2_r.status_code == 200, c_v2_r.text
                assert c_v2_r.json()["version"] == 2

                exec_v2 = client.post(
                    f"/api/v1/tenant/analysis/canvases/{canvas_id}/execute",
                    headers=admin_h,
                    json={"version": 2},
                )
                assert exec_v2.status_code == 200, exec_v2.text
                rows_v2 = {
                    r["channel"]: r["total_revenue"]
                    for r in next(n for n in exec_v2.json()["nodes"] if n["node_id"] == "win1")["rows"]
                }
                assert rows_v2["天猫"] == 310  # 100 + 50 + 160
                assert rows_v2["京东"] == 440

                # 规则影响面接口应命中该画布
                impact_r = client.get(f"/api/v1/tenant/analysis/rules/{rule_set_id}/impact", headers=admin_h)
                assert impact_r.status_code == 200, impact_r.text
                assert any(c["asset_id"] == canvas_id for c in impact_r.json()["canvases"])

                # 画布历史版本列表、差异与回滚（v2 -> 回滚到 v1 生成 v3，再回滚回 v2 生成 v4）
                vers_r = client.get(f"/api/v1/tenant/analysis/canvases/{canvas_id}/versions", headers=admin_h)
                assert vers_r.status_code == 200, vers_r.text
                assert [v["version"] for v in vers_r.json()["items"]] == [2, 1]

                cdiff_r = client.get(
                    f"/api/v1/tenant/analysis/canvases/{canvas_id}/versions/diff",
                    headers=admin_h,
                    params={"from_version": 1, "to_version": 2},
                )
                assert cdiff_r.status_code == 200, cdiff_r.text
                assert cdiff_r.json()["plan_sha256_equal"] is False
                assert len(cdiff_r.json()["rule_version_changes"]) == 1

                rb_r = client.post(
                    f"/api/v1/tenant/analysis/canvases/{canvas_id}/versions/rollback",
                    headers=admin_h,
                    json={"expected_version": 2, "target_version": 1, "note": "回滚核对 v1"},
                )
                assert rb_r.status_code == 200, rb_r.text
                assert rb_r.json()["new_version"] == 3
                assert rb_r.json()["restored_from_version"] == 1

                # 5. 派生数据集：从画布 v3 显式物化 -> 血缘影响面 -> 下游画布消费 -> 上游撤权阻断
                derived_r = client.post(
                    "/api/v1/tenant/analysis/derived-datasets",
                    headers=admin_h,
                    json={
                        "name": "渠道份额派生快照集",
                        "canvas_id": canvas_id,
                        "canvas_version": 3,
                        "node_id": "win1",
                        "port": "output",
                        "project_id": project_id,
                    },
                )
                assert derived_r.status_code == 200, derived_r.text
                derived_ds_id = derived_r.json()["id"]
                assert derived_r.json()["snapshot_version"] == 1
                assert derived_r.json()["row_count"] == 3

                # 下游画布直接消费该派生数据集
                downstream_canvas_r = client.post(
                    "/api/v1/tenant/analysis/canvases",
                    headers=admin_h,
                    json={
                        "name": "派生集下游复用画布",
                        "project_id": project_id,
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "dsrc",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": derived_ds_id},
                                }
                            ],
                            "edges": [],
                        },
                    },
                )
                assert downstream_canvas_r.status_code == 200, downstream_canvas_r.text
                downstream_canvas_id = downstream_canvas_r.json()["id"]
                downstream_exec = client.post(
                    f"/api/v1/tenant/analysis/canvases/{downstream_canvas_id}/execute",
                    headers=admin_h,
                    json={"version": 1},
                )
                assert downstream_exec.status_code == 200, downstream_exec.text
                assert len(downstream_exec.json()["nodes"][0]["rows"]) == 3

                # 血缘影响面：上游指向 ds_main，下游包含 downstream_canvas
                lineage_r = client.get(f"/api/v1/tenant/analysis/datasets/{derived_ds_id}/lineage", headers=admin_h)
                assert lineage_r.status_code == 200, lineage_r.text
                lin = lineage_r.json()
                assert lin["is_derived"] is True
                assert any(u["dataset_id"] == ds_main_id for u in lin["upstream_sources"])
                assert any(d["asset_id"] == downstream_canvas_id for d in lin["downstream_canvases"])

                # 刷新派生数据集产生 snapshot_version = 2
                refresh_r = client.post(
                    f"/api/v1/tenant/analysis/derived-datasets/{derived_ds_id}/refresh",
                    headers=admin_h,
                    json={"expected_version": 1},
                )
                assert refresh_r.status_code == 200, refresh_r.text
                assert refresh_r.json()["snapshot_version"] == 2

                # 6. 扩展导出格式（json / parquet / html / md / canvas_json）端到端生成与下载校验
                for fmt in ("json", "parquet", "html", "md", "canvas_json"):
                    exp_r = client.post(
                        f"/api/v1/tenant/analysis/canvases/{canvas_id}/exports",
                        headers=admin_h,
                        json={"version": 3, "node_id": "win1", "port": "output", "export_format": fmt},
                    )
                    assert exp_r.status_code == 200, f"{fmt}: {exp_r.text}"
                    exp_id = exp_r.json()["id"]
                    dl_r = client.get(f"/api/v1/tenant/analysis/exports/{exp_id}/download", headers=admin_h)
                    assert dl_r.status_code == 200, f"{fmt} download: {dl_r.text}"
                    if fmt == "json":
                        parsed = json.loads(dl_r.content.decode("utf-8"))
                        assert "rows" in parsed
                        assert "evidence" in parsed
                    elif fmt == "parquet":
                        df = pl.read_parquet(io.BytesIO(dl_r.content))
                        assert df.height == 3
                    elif fmt == "html":
                        assert b"<table" in dl_r.content
                    elif fmt == "md":
                        assert "| channel |" in dl_r.content.decode("utf-8")
                    elif fmt == "canvas_json":
                        parsed_c = json.loads(dl_r.content.decode("utf-8"))
                        assert parsed_c["canvas"]["canvas_id"] == canvas_id
                        assert parsed_c["contains_business_rows"] is False

                # 7. 多画布仪表盘：公开+机密卡片，李华查询时仅公开卡片返回数据，机密卡片 status=denied 零泄露
                secret_canvas_r = client.post(
                    "/api/v1/tenant/analysis/canvases",
                    headers=admin_h,
                    json={
                        "name": "机密预算画布",
                        "project_id": project_id,
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "s_src",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": ds_secret_id},
                                }
                            ],
                            "edges": [],
                        },
                    },
                )
                assert secret_canvas_r.status_code == 200, secret_canvas_r.text
                secret_canvas_id = secret_canvas_r.json()["id"]

                dash_r = client.post(
                    "/api/v1/tenant/analysis/dashboards",
                    headers=admin_h,
                    json={
                        "name": "华东渠道经营仪表盘",
                        "project_id": project_id,
                        "layout": {
                            "columns": 12,
                            "widgets": [
                                {
                                    "widget_id": "w_public",
                                    "title": "渠道营收分布",
                                    "widget_type": "table",
                                    "canvas_id": canvas_id,
                                    "node_id": "win1",
                                    "port": "output",
                                    "position": {"x": 0, "y": 0, "w": 6, "h": 4},
                                },
                                {
                                    "widget_id": "w_secret",
                                    "title": "高管机密预算",
                                    "widget_type": "table",
                                    "canvas_id": secret_canvas_id,
                                    "node_id": "s_src",
                                    "port": "output",
                                    "position": {"x": 6, "y": 0, "w": 6, "h": 4},
                                },
                            ],
                        },
                    },
                )
                assert dash_r.status_code == 200, dash_r.text
                dashboard_id = dash_r.json()["id"]

                bob_h = _login(client, username=bob_acc.username, tenant_id=tenant_id_str)
                bob_q = client.post(
                    f"/api/v1/tenant/analysis/dashboards/{dashboard_id}/query",
                    headers=bob_h,
                    json={"filter_values": {}},
                )
                assert bob_q.status_code == 200, bob_q.text
                by_w = {w["widget_id"]: w for w in bob_q.json()["widgets"]}
                assert by_w["w_public"]["status"] == "ok"
                assert by_w["w_public"]["row_count"] == 3
                assert by_w["w_secret"]["status"] == "denied"
                assert by_w["w_secret"]["rows"] == []
                assert "999999" not in bob_q.text

                # 8. 动态与静态报告：动态渲染 -> 静态发布 v1 -> 源数据追加批次后静态快照零漂移 -> 导出 -> 撤权拦截
                rep_r = client.post(
                    "/api/v1/tenant/analysis/reports",
                    headers=admin_h,
                    json={
                        "title": "华东季度渠道报告",
                        "project_id": project_id,
                        "mode": "dynamic",
                        "blocks": [
                            {"block_id": "b1", "block_type": "text", "title": "执行摘要", "content": "季度表现稳健"},
                            {
                                "block_id": "b2",
                                "block_type": "canvas_table",
                                "title": "渠道份额表",
                                "canvas_id": canvas_id,
                                "node_id": "win1",
                                "port": "output",
                            },
                            {
                                "block_id": "b3",
                                "block_type": "ai_conclusion",
                                "title": "统计发现",
                                "content": "京东渠道贡献最高",
                                "conclusion_category": "statistical_finding",
                                "evidence_note": "基于 win1 全量计算",
                                "canvas_id": canvas_id,
                                "node_id": "win1",
                                "port": "output",
                            },
                        ],
                    },
                )
                assert rep_r.status_code == 200, rep_r.text
                report_id = rep_r.json()["id"]

                dyn_r = client.post(
                    f"/api/v1/tenant/analysis/reports/{report_id}/render",
                    headers=admin_h,
                    json={"parameter_values": {}},
                )
                assert dyn_r.status_code == 200, dyn_r.text
                assert len(dyn_r.json()["blocks"]) == 3

                pub_r = client.post(
                    f"/api/v1/tenant/analysis/reports/{report_id}/publish",
                    headers=admin_h,
                    json={"version": 1, "publish_note": "季度封版 v1"},
                )
                assert pub_r.status_code == 200, pub_r.text
                snap_v1_sha = pub_r.json()["snapshot_sha256"]
                snap_v1_rows = next(b for b in pub_r.json()["frozen_blocks"] if b["block_id"] == "b2")["rows"]

                # 向源数据追加新批次（新增营收 8000），静态快照 v1 绝不漂移，而动态渲染反映新值
                append_r = client.post(
                    f"/api/v1/tenant/analysis/datasets/{ds_main_id}/batches",
                    headers=admin_h,
                    json={
                        "expected_version": 2,
                        "original_filename": "append.csv",
                        "batch_label": "二月补录",
                        "xlsx": base64.b64encode(b"channel,month,revenue\nTMall,2026-03,8000\n").decode("ascii"),
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": [
                            {"index": 1, "name": "channel", "kind": "dimension"},
                            {"index": 2, "name": "month", "kind": "dimension"},
                            {"index": 3, "name": "revenue", "kind": "measure"},
                        ],
                    },
                )
                assert append_r.status_code == 200, append_r.text

                snaps_list = client.get(f"/api/v1/tenant/analysis/reports/{report_id}/snapshots", headers=admin_h)
                assert snaps_list.status_code == 200, snaps_list.text
                assert len(snaps_list.json()["items"]) == 1

                snap_again = client.get(f"/api/v1/tenant/analysis/reports/{report_id}/snapshots/1", headers=admin_h)
                assert snap_again.status_code == 200, snap_again.text
                assert snap_again.json()["snapshot_sha256"] == snap_v1_sha
                assert (
                    next(b for b in snap_again.json()["frozen_blocks"] if b["block_id"] == "b2")["rows"] == snap_v1_rows
                )

                for rfmt in ("html", "md", "json"):
                    rexp = client.get(
                        f"/api/v1/tenant/analysis/reports/{report_id}/snapshots/1/export",
                        headers=admin_h,
                        params={"export_format": rfmt},
                    )
                    assert rexp.status_code == 200, f"report export {rfmt}: {rexp.text}"

                # 9. 上游撤权实测：撤销李华对 ds_main 的授权后，静态报告快照读取（403）与下游派生消费均立即拦截
                # 先让李华正常读取一次静态报告快照 v1（需 read/run）
                assert (
                    client.get(f"/api/v1/tenant/analysis/reports/{report_id}/snapshots/1", headers=bob_h).status_code
                    == 200
                )
                # 撤销李华对 ds_main 的策略
                revoke_pol = client.put(
                    f"/api/v1/tenant/analysis/datasets/{ds_main_id}/policies",
                    headers=admin_h,
                    json={
                        "version": 3,
                        "policies": [
                            {
                                "grantee_type": "employee",
                                "grantee_id": admin_emp_id,
                                "project_id": project_id,
                                "effect": "allow",
                                "row_scope_mode": "all_rows",
                                "allowed_operations": ["read", "run", "edit", "combine", "code", "export"],
                                "model_access_level": "none",
                            },
                        ],
                    },
                )
                assert revoke_pol.status_code == 200, revoke_pol.text

                # 撤权后李华读取静态报告快照 v1 与导出均被 403 阻断
                revoked_snap = client.get(f"/api/v1/tenant/analysis/reports/{report_id}/snapshots/1", headers=bob_h)
                assert revoked_snap.status_code == 403, revoked_snap.text
                revoked_exp = client.get(
                    f"/api/v1/tenant/analysis/reports/{report_id}/snapshots/1/export",
                    headers=bob_h,
                    params={"export_format": "html"},
                )
                assert revoked_exp.status_code == 403, revoked_exp.text

                # 授予李华派生集 read/run，证明因上游 ds_main 已撤权，运行下游画布仍被 403 阻断
                pol_derived = client.put(
                    f"/api/v1/tenant/analysis/datasets/{derived_ds_id}/policies",
                    headers=admin_h,
                    json={
                        "version": 2,
                        "policies": [
                            {
                                "grantee_type": "employee",
                                "grantee_id": admin_emp_id,
                                "project_id": project_id,
                                "effect": "allow",
                                "row_scope_mode": "all_rows",
                                "allowed_operations": ["read", "run", "edit", "export"],
                                "model_access_level": "none",
                            },
                            {
                                "grantee_type": "employee",
                                "grantee_id": bob_emp_id,
                                "project_id": project_id,
                                "effect": "allow",
                                "row_scope_mode": "all_rows",
                                "allowed_operations": ["read", "run"],
                                "model_access_level": "none",
                            },
                        ],
                    },
                )
                assert pol_derived.status_code == 200, pol_derived.text
                revoked_derived_exec = client.post(
                    f"/api/v1/tenant/analysis/canvases/{downstream_canvas_id}/execute",
                    headers=bob_h,
                    json={"version": 1},
                )
                assert revoked_derived_exec.status_code == 403, revoked_derived_exec.text
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))
            assert UUID(tenant_id_str) == tenant_a.tenant_id


def test_derived_upstream_revocation_readback_channels_and_report_export_audit(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """PR #343 阻塞回归：派生集上游撤 run / 撤 code / 删除在 4 条回读通道全部阻断，且静态报告导出放行/拒绝均落审计。"""
    storage_root = tmp_path / "phase2_blocker_reg"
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
            app_instance = create_app(settings=settings)
            tenant_a = sample.tenants["A"]
            tenant_id_str = str(tenant_a.tenant_id)
            tenant_db_url = (
                make_url(platform_url).set(database=tenant_a.database_name).render_as_string(hide_password=False)
            )

            def _fetch_report_export_audits() -> list[tuple[str, str | None, dict[str, object]]]:
                eng = create_engine(tenant_db_url, poolclass=NullPool)
                try:
                    with eng.connect() as conn:
                        rows = conn.execute(
                            select(
                                TenantAuditEvent.outcome,
                                TenantAuditEvent.denied_reason,
                                TenantAuditEvent.detail,
                            )
                            .where(TenantAuditEvent.action == "analysis_report.export")
                            .order_by(TenantAuditEvent.occurred_at.asc(), TenantAuditEvent.id.asc())
                        ).all()
                        return [(str(o), d, dict(j or {})) for o, d, j in rows]
                finally:
                    eng.dispose()

            with TestClient(app_instance) as client:
                admin_h = _login(client, username=tenant_a.initial_admin_username, tenant_id=tenant_id_str)
                me_r = client.get("/api/v1/session/me", headers=admin_h)
                assert me_r.status_code == 200, me_r.text
                admin_emp_id = str(me_r.json()["employee"]["employee_id"])

                # 1. 上传上游数据集 U（并授予管理员全操作含 code + export）
                ds_u = _upload_csv_dataset(
                    client,
                    admin_h,
                    name="上游区域销售源表",
                    csv_text="channel,month,revenue\n[click](javascript:alert(1)),2026-01,40\n华南,2026-01,20\n",
                )
                ds_u_id = str(ds_u["id"])
                u_ver = 1

                def _set_u_ops(ops: list[str]) -> None:
                    nonlocal u_ver
                    r = client.put(
                        f"/api/v1/tenant/analysis/datasets/{ds_u_id}/policies",
                        headers=admin_h,
                        json={
                            "version": u_ver,
                            "policies": [
                                {
                                    "grantee_type": "employee",
                                    "grantee_id": admin_emp_id,
                                    "effect": "allow",
                                    "row_scope_mode": "all_rows",
                                    "allowed_operations": ops,
                                    "model_access_level": "none",
                                }
                            ],
                        },
                    )
                    assert r.status_code == 200, r.text
                    u_ver += 1

                _set_u_ops(["read", "run", "edit", "combine", "code", "export"])

                # 附加回归：未在库中存在的伪手机号 UUID 放进 rule_set_id 必须被 check_constants 拦截（422）
                fake_phone_canvas = client.post(
                    "/api/v1/tenant/analysis/canvases",
                    headers=admin_h,
                    json={
                        "name": "伪造规则编号探测画布",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "src",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": ds_u_id},
                                },
                                {
                                    "id": "std",
                                    "type": "standardize",
                                    "config_version": 1,
                                    "config": {
                                        "column": "channel",
                                        "rule_set_id": "13800138-0000-4000-8000-013800138000",
                                        "rule_version": 1,
                                        "rules": [{"kind": "exact_map", "mapping": {"华南": "华南区"}}],
                                    },
                                },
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
                        },
                    },
                )
                assert fake_phone_canvas.status_code == 422, fake_phone_canvas.text

                # 2. 用 SQL 节点读取 U 建立画布 C1，再显式物化为派生集 D（血缘记录 U 需 code）
                c1_r = client.post(
                    "/api/v1/tenant/analysis/canvases",
                    headers=admin_h,
                    json={
                        "name": "上游SQL加工画布",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "src_u",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": ds_u_id},
                                },
                                {
                                    "id": "sql_u",
                                    "type": "sql",
                                    "config_version": 1,
                                    "config": {
                                        "sql": 'SELECT "channel", sum("revenue") FROM dataset GROUP BY "channel"',
                                        "code_source": "user",
                                    },
                                },
                            ],
                            "edges": [
                                {
                                    "id": "e1",
                                    "source": "src_u",
                                    "source_port": "output",
                                    "target": "sql_u",
                                    "target_port": "main",
                                    "ordinal": 0,
                                }
                            ],
                        },
                    },
                )
                assert c1_r.status_code == 200, c1_r.text
                c1_id = c1_r.json()["id"]

                d_r = client.post(
                    "/api/v1/tenant/analysis/derived-datasets",
                    headers=admin_h,
                    json={
                        "name": "派生区域汇总D",
                        "canvas_id": c1_id,
                        "canvas_version": 1,
                        "node_id": "sql_u",
                        "port": "output",
                    },
                )
                assert d_r.status_code == 200, d_r.text
                ds_d_id = d_r.json()["id"]

                # 3. 下游画布 C2 消费派生集 D，发布静态报告 R(v1) 并创建 CSV 导出 E
                c2_r = client.post(
                    "/api/v1/tenant/analysis/canvases",
                    headers=admin_h,
                    json={
                        "name": "派生下游画布C2",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "src_d",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": ds_d_id},
                                }
                            ],
                            "edges": [],
                        },
                    },
                )
                assert c2_r.status_code == 200, c2_r.text
                c2_id = c2_r.json()["id"]

                exp_r = client.post(
                    f"/api/v1/tenant/analysis/canvases/{c2_id}/exports",
                    headers=admin_h,
                    json={"version": 1, "node_id": "src_d", "port": "output", "export_format": "csv"},
                )
                assert exp_r.status_code == 200, exp_r.text
                export_id = exp_r.json()["id"]

                rep_r = client.post(
                    "/api/v1/tenant/analysis/reports",
                    headers=admin_h,
                    json={
                        "title": "派生静态报告",
                        "mode": "static",
                        "blocks": [
                            {
                                "block_id": "b_d",
                                "block_type": "canvas_table",
                                "title": "派生汇总表",
                                "canvas_id": c2_id,
                                "node_id": "src_d",
                                "port": "output",
                            }
                        ],
                    },
                )
                assert rep_r.status_code == 200, rep_r.text
                report_id = rep_r.json()["id"]

                pub_r = client.post(
                    f"/api/v1/tenant/analysis/reports/{report_id}/publish",
                    headers=admin_h,
                    json={"version": 1, "publish_note": "封版 v1"},
                )
                assert pub_r.status_code == 200, pub_r.text
                # 验证派生来源在报告快照证据中记录了 snapshot_version
                assert pub_r.json()["evidence"]["sources"][0]["input_version"] == 1

                # 4. 正常导出静态报告快照（MD）-> 验证 Markdown 链接转义 + 落库 ALLOWED 访问审计
                md_ok = client.get(
                    f"/api/v1/tenant/analysis/reports/{report_id}/snapshots/1/export",
                    headers=admin_h,
                    params={"export_format": "md"},
                )
                assert md_ok.status_code == 200, md_ok.text
                assert "\\[click\\]\\(javascript:alert\\(1\\)\\)" in md_ok.content.decode("utf-8")
                audits_after_allow = _fetch_report_export_audits()
                assert len(audits_after_allow) == 1
                assert audits_after_allow[0][0] == "allowed"
                assert audits_after_allow[0][2]["report_id"] == report_id
                assert audits_after_allow[0][2]["publish_version"] == 1
                assert audits_after_allow[0][2]["export_format"] == "md"
                assert int(str(audits_after_allow[0][2]["file_size_bytes"])) > 0

                def _assert_all_four_channels_blocked() -> None:
                    snap_get = client.get(
                        f"/api/v1/tenant/analysis/reports/{report_id}/snapshots/1",
                        headers=admin_h,
                    )
                    assert snap_get.status_code == 403, snap_get.text
                    snap_exp = client.get(
                        f"/api/v1/tenant/analysis/reports/{report_id}/snapshots/1/export",
                        headers=admin_h,
                        params={"export_format": "json"},
                    )
                    assert snap_exp.status_code == 403, snap_exp.text
                    dl = client.get(f"/api/v1/tenant/analysis/exports/{export_id}/download", headers=admin_h)
                    assert dl.status_code == 403, dl.text
                    ver = client.post(f"/api/v1/tenant/analysis/exports/{export_id}/verify", headers=admin_h, json={})
                    assert ver.status_code == 200, ver.text
                    vb = ver.json()
                    assert vb["verified"] is False
                    assert vb["status"] == "insufficient_permission"
                    assert vb["expected_row_count"] is None
                    assert vb["expected_result_sha256"] is None

                # 5. 场景 A：撤销上游 U 的 run（保留 read），D 权限不变 -> 4 条回读通道阻断 + 落 DENIED 审计
                _set_u_ops(["read"])
                _assert_all_four_channels_blocked()
                audits_after_deny = _fetch_report_export_audits()
                assert len(audits_after_deny) == 2
                assert audits_after_deny[1][0] == "denied"
                assert audits_after_deny[1][2]["report_id"] == report_id
                assert audits_after_deny[1][2]["export_format"] == "json"
                assert audits_after_deny[1][2]["reason"] is not None

                # 6. 场景 B：恢复 U 的 run/export，但撤销 code -> 4 条回读通道全部阻断
                _set_u_ops(["read", "run", "export"])
                _assert_all_four_channels_blocked()

                # 7. 场景 C：恢复 U 全权限、删除 C1 并删除上游 U -> 4 条回读通道全部阻断
                _set_u_ops(["read", "run", "edit", "combine", "code", "export"])
                del_c1 = client.delete(
                    f"/api/v1/tenant/analysis/canvases/{c1_id}",
                    headers=admin_h,
                    params={"version": 1},
                )
                assert del_c1.status_code == 200, del_c1.text
                del_u = client.delete(
                    f"/api/v1/tenant/analysis/datasets/{ds_u_id}",
                    headers=admin_h,
                    params={"version": u_ver},
                )
                assert del_u.status_code == 200, del_u.text
                _assert_all_four_channels_blocked()
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_phase2_astra_blockers_pinned_lineage_export_propagation_and_snapshot_read_audit(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """第二阶段 Astra R1 三项阻塞全覆盖回归测试：
    1. 历史快照版本固定与逐层复核：
       - 换源（D1 来自 A -> R1 与嵌套 E -> 切到 B 刷新为 D2 -> 撤销 A 保留 B/D/E）：
         R1 读取/导出与 E 执行全 403，D2 可读；
       - 同源范围收窄（D1 全量 -> R_wide 与 E_wide -> 收窄 A 范围刷新为 D2）：
         窄范围用户可读 D2，但读/导出 R_wide 与执行 E_wide 全 403；
       - 仅升级标准化规则但权限不变（规则 v1->v2 刷新 D2）：R_rule v1 仍可 200 读取原规则 v1 数值零漂移；
       - 证据缺失（清空派生 input_version）：静态快照与嵌套派生均 fail-closed 返回 403。
    2. 上游导出权传递：
       - 仅撤 A 的 export（保留 A 的 run 与 D/E 的 run+export）：
         普通画布执行与静态快照查看 200 不受额外限制，导出/下载/发布/报告导出全 403；
       - 保留 A 全量 run，仅收窄 A 的 export 行范围或字段策略：普通查看 200，导出/下载/报告导出全 403。
    3. 静态快照查看（GET）放行与拒绝均在只读事务外可靠提交 TenantAuditEvent（不含业务行）。
    """
    storage_root = tmp_path / "phase2_astra_r1"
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
            app_instance = create_app(settings=settings)
            tenant_a = sample.tenants["A"]
            tenant_id_str = str(tenant_a.tenant_id)
            tenant_db_url = (
                make_url(platform_url).set(database=tenant_a.database_name).render_as_string(hide_password=False)
            )

            def _fetch_audits(action: str) -> list[tuple[str, str | None, str | None, dict[str, object]]]:
                eng = create_engine(tenant_db_url, poolclass=NullPool)
                try:
                    with eng.connect() as conn:
                        rows = conn.execute(
                            select(
                                TenantAuditEvent.outcome,
                                TenantAuditEvent.denied_reason,
                                TenantAuditEvent.target_id,
                                TenantAuditEvent.detail,
                            )
                            .where(TenantAuditEvent.action == action)
                            .order_by(TenantAuditEvent.occurred_at.asc(), TenantAuditEvent.id.asc())
                        ).all()
                        return [(str(o), d, str(t) if t is not None else None, dict(j or {})) for o, d, t, j in rows]
                finally:
                    eng.dispose()

            with TestClient(app_instance) as client:
                admin_h = _login(client, username=tenant_a.initial_admin_username, tenant_id=tenant_id_str)
                me_r = client.get("/api/v1/session/me", headers=admin_h)
                assert me_r.status_code == 200, me_r.text
                admin_emp_id = str(me_r.json()["employee"]["employee_id"])
                admin_dept_id = str(next(iter(tenant_a.departments.values())))

                # 准备两个同结构上游文件集 A 与 B
                ds_a = _upload_csv_dataset(
                    client,
                    admin_h,
                    name="上游源表A",
                    csv_text="channel,month,revenue\neast,2026-01,1000\nwest,2026-01,500\n",
                )
                ds_b = _upload_csv_dataset(
                    client,
                    admin_h,
                    name="上游源表B",
                    csv_text="channel,month,revenue\neast,2026-01,2000\nwest,2026-01,800\n",
                )
                ds_a_id, ds_b_id = str(ds_a["id"]), str(ds_b["id"])
                ds_vers: dict[str, int] = {ds_a_id: 1, ds_b_id: 1}

                def _put_policies(ds_id: str, policies: list[dict[str, object]]) -> None:
                    r = client.put(
                        f"/api/v1/tenant/analysis/datasets/{ds_id}/policies",
                        headers=admin_h,
                        json={"version": ds_vers[ds_id], "policies": policies},
                    )
                    assert r.status_code == 200, r.text
                    ds_vers[ds_id] += 1

                def _full_allow_policy(emp_id: str) -> dict[str, object]:
                    return {
                        "grantee_type": "employee",
                        "grantee_id": emp_id,
                        "effect": "allow",
                        "row_scope_mode": "all_rows",
                        "allowed_operations": ["read", "run", "edit", "combine", "code", "export"],
                        "model_access_level": "none",
                    }

                _put_policies(ds_a_id, [_full_allow_policy(admin_emp_id)])
                _put_policies(ds_b_id, [_full_allow_policy(admin_emp_id)])

                # -----------------------------------------------------------
                # 场景 1a（换源）：D1 来自 A -> 发布 R1 与嵌套派生 E -> 画布切到 B 刷新为 D2 -> 撤销 A 保留 B/D/E
                # -----------------------------------------------------------
                c_src_r = client.post(
                    "/api/v1/tenant/analysis/canvases",
                    headers=admin_h,
                    json={
                        "name": "派生源画布",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {"id": "n1", "type": "dataset", "config_version": 1, "config": {"dataset_id": ds_a_id}}
                            ],
                            "edges": [],
                        },
                    },
                )
                assert c_src_r.status_code == 200, c_src_r.text
                c_src_id = str(c_src_r.json()["id"])

                d_create = client.post(
                    "/api/v1/tenant/analysis/derived-datasets",
                    headers=admin_h,
                    json={
                        "name": "一级派生集D",
                        "canvas_id": c_src_id,
                        "canvas_version": 1,
                        "node_id": "n1",
                        "port": "output",
                    },
                )
                assert d_create.status_code == 200, d_create.text
                ds_d_id = str(d_create.json()["id"])
                ds_vers[ds_d_id] = int(d_create.json()["version"])

                c_read_d_r = client.post(
                    "/api/v1/tenant/analysis/canvases",
                    headers=admin_h,
                    json={
                        "name": "消费D画布",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {"id": "d1", "type": "dataset", "config_version": 1, "config": {"dataset_id": ds_d_id}}
                            ],
                            "edges": [],
                        },
                    },
                )
                assert c_read_d_r.status_code == 200, c_read_d_r.text
                c_read_d_id = str(c_read_d_r.json()["id"])

                # 创建嵌套二级派生集 E（依赖 D1，血缘应固定 input_version=1）
                e_create = client.post(
                    "/api/v1/tenant/analysis/derived-datasets",
                    headers=admin_h,
                    json={
                        "name": "嵌套二级派生集E",
                        "canvas_id": c_read_d_id,
                        "canvas_version": 1,
                        "node_id": "d1",
                        "port": "output",
                    },
                )
                assert e_create.status_code == 200, e_create.text
                ds_e_id = str(e_create.json()["id"])
                ds_vers[ds_e_id] = int(e_create.json()["version"])

                c_read_e_r = client.post(
                    "/api/v1/tenant/analysis/canvases",
                    headers=admin_h,
                    json={
                        "name": "消费E画布",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {"id": "e1", "type": "dataset", "config_version": 1, "config": {"dataset_id": ds_e_id}}
                            ],
                            "edges": [],
                        },
                    },
                )
                assert c_read_e_r.status_code == 200, c_read_e_r.text
                c_read_e_id = str(c_read_e_r.json()["id"])

                # 预建来自 D1 与 E 的可复核导出（供场景 2 验证旧文件下载）
                exp_d_r = client.post(
                    f"/api/v1/tenant/analysis/canvases/{c_read_d_id}/exports",
                    headers=admin_h,
                    json={"version": 1, "node_id": "d1", "port": "output", "export_format": "csv"},
                )
                assert exp_d_r.status_code == 200, exp_d_r.text
                exp_d_id = str(exp_d_r.json()["id"])

                exp_e_r = client.post(
                    f"/api/v1/tenant/analysis/canvases/{c_read_e_id}/exports",
                    headers=admin_h,
                    json={"version": 1, "node_id": "e1", "port": "output", "export_format": "csv"},
                )
                assert exp_e_r.status_code == 200, exp_e_r.text
                exp_e_id = str(exp_e_r.json()["id"])

                # 基于 D1 发布静态报告 R1（v1 含 A 的 1000/500）
                rep_r1 = client.post(
                    "/api/v1/tenant/analysis/reports",
                    headers=admin_h,
                    json={
                        "title": "D1静态封版报告",
                        "mode": "static",
                        "blocks": [
                            {
                                "block_id": "b1",
                                "block_type": "canvas_table",
                                "title": "渠道营收",
                                "canvas_id": c_read_d_id,
                                "node_id": "d1",
                                "port": "output",
                            }
                        ],
                    },
                )
                assert rep_r1.status_code == 200, rep_r1.text
                rep_r1_id = str(rep_r1.json()["id"])
                pub_r1 = client.post(
                    f"/api/v1/tenant/analysis/reports/{rep_r1_id}/publish",
                    headers=admin_h,
                    json={"version": 1, "publish_note": "基于 D1(A) 封版"},
                )
                assert pub_r1.status_code == 200, pub_r1.text
                r1_sha = str(pub_r1.json()["snapshot_sha256"])

                # 验证正常 GET 快照（200）落库 ALLOWED 审计（无业务行）
                snap_ok = client.get(f"/api/v1/tenant/analysis/reports/{rep_r1_id}/snapshots/1", headers=admin_h)
                assert snap_ok.status_code == 200, snap_ok.text
                read_audits = _fetch_audits("analysis_report.snapshot_read")
                assert len(read_audits) == 1
                assert read_audits[0][0] == "allowed"
                assert read_audits[0][2] == rep_r1_id
                assert read_audits[0][3]["report_id"] == rep_r1_id
                assert read_audits[0][3]["publish_version"] == 1
                assert read_audits[0][3]["snapshot_sha256"] == r1_sha
                assert read_audits[0][3]["reason"] is None
                assert "1000" not in json.dumps(read_audits[0][3], ensure_ascii=False)

                # -----------------------------------------------------------
                # 场景 2（上游导出权传递）：在 D 仍为 D1 时验证仅撤/收窄 A 的 export 权限
                # -----------------------------------------------------------
                # 2a：仅撤销 A 的 export（保留 A 的 read/run，D 与 E 保持全权限含 export）
                _put_policies(
                    ds_a_id,
                    [
                        {
                            "grantee_type": "employee",
                            "grantee_id": admin_emp_id,
                            "effect": "allow",
                            "row_scope_mode": "all_rows",
                            "allowed_operations": ["read", "run", "combine", "code"],
                            "model_access_level": "none",
                        }
                    ],
                )
                # 普通查看不受额外限制
                assert (
                    client.post(
                        f"/api/v1/tenant/analysis/canvases/{c_read_d_id}/execute",
                        headers=admin_h,
                        json={"version": 1},
                    ).status_code
                    == 200
                )
                assert (
                    client.post(
                        f"/api/v1/tenant/analysis/canvases/{c_read_e_id}/execute",
                        headers=admin_h,
                        json={"version": 1},
                    ).status_code
                    == 200
                )
                assert (
                    client.get(
                        f"/api/v1/tenant/analysis/reports/{rep_r1_id}/snapshots/1",
                        headers=admin_h,
                    ).status_code
                    == 200
                )
                # 全部交付/导出通道均应 403 阻断
                assert (
                    client.post(
                        f"/api/v1/tenant/analysis/canvases/{c_read_d_id}/exports",
                        headers=admin_h,
                        json={"version": 1, "node_id": "d1", "port": "output", "export_format": "csv"},
                    ).status_code
                    == 403
                )
                assert (
                    client.post(
                        f"/api/v1/tenant/analysis/canvases/{c_read_e_id}/exports",
                        headers=admin_h,
                        json={"version": 1, "node_id": "e1", "port": "output", "export_format": "csv"},
                    ).status_code
                    == 403
                )
                assert (
                    client.get(f"/api/v1/tenant/analysis/exports/{exp_d_id}/download", headers=admin_h).status_code
                    == 403
                )
                assert (
                    client.get(f"/api/v1/tenant/analysis/exports/{exp_e_id}/download", headers=admin_h).status_code
                    == 403
                )
                assert (
                    client.get(
                        f"/api/v1/tenant/analysis/reports/{rep_r1_id}/snapshots/1/export",
                        headers=admin_h,
                        params={"export_format": "json"},
                    ).status_code
                    == 403
                )
                assert (
                    client.post(
                        f"/api/v1/tenant/analysis/reports/{rep_r1_id}/publish",
                        headers=admin_h,
                        json={"version": 1, "publish_note": "缺上游 export 不应发布"},
                    ).status_code
                    == 403
                )

                # 2b：通过部门授予 A 全量 run，仅通过员工授予 A 收窄行过滤（channel == east）的 export
                _put_policies(
                    ds_a_id,
                    [
                        {
                            "grantee_type": "department",
                            "grantee_id": admin_dept_id,
                            "include_descendants": True,
                            "effect": "allow",
                            "row_scope_mode": "all_rows",
                            "allowed_operations": ["read", "run", "combine", "code"],
                            "model_access_level": "none",
                        },
                        {
                            "grantee_type": "employee",
                            "grantee_id": admin_emp_id,
                            "effect": "allow",
                            "row_scope_mode": "business_key",
                            "row_scope_config": {"column": "channel", "values": ["east"]},
                            "allowed_operations": ["read", "run", "export"],
                            "model_access_level": "none",
                        },
                    ],
                )
                assert (
                    client.get(
                        f"/api/v1/tenant/analysis/reports/{rep_r1_id}/snapshots/1",
                        headers=admin_h,
                    ).status_code
                    == 200
                )
                assert (
                    client.post(
                        f"/api/v1/tenant/analysis/canvases/{c_read_d_id}/exports",
                        headers=admin_h,
                        json={"version": 1, "node_id": "d1", "port": "output", "export_format": "csv"},
                    ).status_code
                    == 403
                )
                assert (
                    client.get(f"/api/v1/tenant/analysis/exports/{exp_d_id}/download", headers=admin_h).status_code
                    == 403
                )
                assert (
                    client.get(
                        f"/api/v1/tenant/analysis/reports/{rep_r1_id}/snapshots/1/export",
                        headers=admin_h,
                        params={"export_format": "json"},
                    ).status_code
                    == 403
                )
                assert (
                    client.post(
                        f"/api/v1/tenant/analysis/reports/{rep_r1_id}/publish",
                        headers=admin_h,
                        json={"version": 1, "publish_note": "上游 export 行收窄不应发布"},
                    ).status_code
                    == 403
                )

                # 2c：通过部门授予 A 全量 run（plain），仅通过员工授予 A 的 export 字段 revenue 降级为 mask
                _put_policies(
                    ds_a_id,
                    [
                        {
                            "grantee_type": "department",
                            "grantee_id": admin_dept_id,
                            "include_descendants": True,
                            "effect": "allow",
                            "row_scope_mode": "all_rows",
                            "allowed_operations": ["read", "run", "combine", "code"],
                            "model_access_level": "none",
                        },
                        {
                            "grantee_type": "employee",
                            "grantee_id": admin_emp_id,
                            "effect": "allow",
                            "row_scope_mode": "all_rows",
                            "field_policies": {"revenue": "mask"},
                            "allowed_operations": ["read", "export"],
                            "model_access_level": "none",
                        },
                    ],
                )
                assert (
                    client.get(
                        f"/api/v1/tenant/analysis/reports/{rep_r1_id}/snapshots/1",
                        headers=admin_h,
                    ).status_code
                    == 200
                )
                assert (
                    client.post(
                        f"/api/v1/tenant/analysis/canvases/{c_read_d_id}/exports",
                        headers=admin_h,
                        json={"version": 1, "node_id": "d1", "port": "output", "export_format": "csv"},
                    ).status_code
                    == 403
                )
                assert (
                    client.get(f"/api/v1/tenant/analysis/exports/{exp_d_id}/download", headers=admin_h).status_code
                    == 403
                )
                assert (
                    client.get(
                        f"/api/v1/tenant/analysis/reports/{rep_r1_id}/snapshots/1/export",
                        headers=admin_h,
                        params={"export_format": "json"},
                    ).status_code
                    == 403
                )
                assert (
                    client.post(
                        f"/api/v1/tenant/analysis/reports/{rep_r1_id}/publish",
                        headers=admin_h,
                        json={"version": 1, "publish_note": "上游 export 列降级不应发布"},
                    ).status_code
                    == 403
                )

                # 恢复 A 全权限后，完成场景 1a（换源）：把派生源画布切到 B 并刷新 D -> D2，然后撤销 A
                _put_policies(ds_a_id, [_full_allow_policy(admin_emp_id)])
                upd_src = client.post(
                    "/api/v1/tenant/analysis/canvases",
                    headers=admin_h,
                    json={
                        "id": c_src_id,
                        "version": 1,
                        "name": "派生源画布",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {"id": "n1", "type": "dataset", "config_version": 1, "config": {"dataset_id": ds_b_id}}
                            ],
                            "edges": [],
                        },
                    },
                )
                assert upd_src.status_code == 200, upd_src.text
                ref_d2 = client.post(
                    f"/api/v1/tenant/analysis/derived-datasets/{ds_d_id}/refresh",
                    headers=admin_h,
                    json={"expected_version": ds_vers[ds_d_id]},
                )
                assert ref_d2.status_code == 200, ref_d2.text
                ds_vers[ds_d_id] = int(ref_d2.json()["version"])

                # 彻底撤销 A 权限，但保留 B、D、E 全部权限
                _put_policies(ds_a_id, [])
                # 读取已切换至 B 的 D2 仍应成功并看到 B 的 2000（绝不含 A 的 1000）
                exec_d2 = client.post(
                    f"/api/v1/tenant/analysis/canvases/{c_read_d_id}/execute",
                    headers=admin_h,
                    json={"version": 1},
                )
                assert exec_d2.status_code == 200, exec_d2.text
                assert "2000" in exec_d2.text
                assert "1000" not in exec_d2.text

                # 旧静态报告 R1（v1 冻结了 D1=A 的 1000）与旧嵌套派生 E（依赖 D1=A）必须 403 拒绝并落 DENIED 审计
                read_before_deny = len(_fetch_audits("analysis_report.snapshot_read"))
                r1_get_denied = client.get(
                    f"/api/v1/tenant/analysis/reports/{rep_r1_id}/snapshots/1",
                    headers=admin_h,
                )
                assert r1_get_denied.status_code == 403, r1_get_denied.text
                read_after_deny = _fetch_audits("analysis_report.snapshot_read")
                assert len(read_after_deny) == read_before_deny + 1
                assert read_after_deny[-1][0] == "denied"
                assert read_after_deny[-1][2] == rep_r1_id
                assert read_after_deny[-1][3]["publish_version"] == 1
                assert read_after_deny[-1][3]["snapshot_sha256"] is None
                assert read_after_deny[-1][3]["reason"] is not None

                assert (
                    client.get(
                        f"/api/v1/tenant/analysis/reports/{rep_r1_id}/snapshots/1/export",
                        headers=admin_h,
                        params={"export_format": "json"},
                    ).status_code
                    == 403
                )
                assert (
                    client.post(
                        f"/api/v1/tenant/analysis/canvases/{c_read_e_id}/execute",
                        headers=admin_h,
                        json={"version": 1},
                    ).status_code
                    == 403
                )

                # -----------------------------------------------------------
                # 场景 1b（同源刷新收窄取数范围）：宽范围 D3(all_rows) -> R_wide & E_wide -> 窄范围刷新 D4(east)
                # -----------------------------------------------------------
                _put_policies(ds_a_id, [_full_allow_policy(admin_emp_id)])
                upd_back = client.post(
                    "/api/v1/tenant/analysis/canvases",
                    headers=admin_h,
                    json={
                        "id": c_src_id,
                        "version": 2,
                        "name": "派生源画布",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {"id": "n1", "type": "dataset", "config_version": 1, "config": {"dataset_id": ds_a_id}}
                            ],
                            "edges": [],
                        },
                    },
                )
                assert upd_back.status_code == 200, upd_back.text
                ref_d3 = client.post(
                    f"/api/v1/tenant/analysis/derived-datasets/{ds_d_id}/refresh",
                    headers=admin_h,
                    json={"expected_version": ds_vers[ds_d_id]},
                )
                assert ref_d3.status_code == 200, ref_d3.text
                ds_vers[ds_d_id] = int(ref_d3.json()["version"])

                e_wide_r = client.post(
                    "/api/v1/tenant/analysis/derived-datasets",
                    headers=admin_h,
                    json={
                        "name": "宽范围嵌套派生E2",
                        "canvas_id": c_read_d_id,
                        "canvas_version": 1,
                        "node_id": "d1",
                        "port": "output",
                    },
                )
                assert e_wide_r.status_code == 200, e_wide_r.text
                ds_e_wide_id = str(e_wide_r.json()["id"])
                c_e_wide = client.post(
                    "/api/v1/tenant/analysis/canvases",
                    headers=admin_h,
                    json={
                        "name": "宽范围E2画布",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "ew",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": ds_e_wide_id},
                                }
                            ],
                            "edges": [],
                        },
                    },
                )
                assert c_e_wide.status_code == 200, c_e_wide.text
                c_e_wide_id = str(c_e_wide.json()["id"])

                pub_r1_v2 = client.post(
                    f"/api/v1/tenant/analysis/reports/{rep_r1_id}/publish",
                    headers=admin_h,
                    json={"version": 1, "publish_note": "基于 D3(all_rows) 封版"},
                )
                assert pub_r1_v2.status_code == 200, pub_r1_v2.text

                # 收窄 A 的行范围为 east 并刷新 D -> D4（仅含 east 行）
                _put_policies(
                    ds_a_id,
                    [
                        {
                            "grantee_type": "employee",
                            "grantee_id": admin_emp_id,
                            "effect": "allow",
                            "row_scope_mode": "business_key",
                            "row_scope_config": {"column": "channel", "values": ["east"]},
                            "allowed_operations": ["read", "run", "edit", "combine", "code", "export"],
                            "model_access_level": "none",
                        }
                    ],
                )
                ref_d4 = client.post(
                    f"/api/v1/tenant/analysis/derived-datasets/{ds_d_id}/refresh",
                    headers=admin_h,
                    json={"expected_version": ds_vers[ds_d_id]},
                )
                assert ref_d4.status_code == 200, ref_d4.text
                ds_vers[ds_d_id] = int(ref_d4.json()["version"])

                # 窄范围下直接读新快照 D4 放行（仅 east）
                exec_d4 = client.post(
                    f"/api/v1/tenant/analysis/canvases/{c_read_d_id}/execute",
                    headers=admin_h,
                    json={"version": 1},
                )
                assert exec_d4.status_code == 200, exec_d4.text
                # 但旧静态报告 v2 与旧宽范围嵌套 E2 必须按 D3 的 all_rows 复核 -> 403
                assert (
                    client.get(
                        f"/api/v1/tenant/analysis/reports/{rep_r1_id}/snapshots/2",
                        headers=admin_h,
                    ).status_code
                    == 403
                )
                assert (
                    client.get(
                        f"/api/v1/tenant/analysis/reports/{rep_r1_id}/snapshots/2/export",
                        headers=admin_h,
                        params={"export_format": "json"},
                    ).status_code
                    == 403
                )
                assert (
                    client.post(
                        f"/api/v1/tenant/analysis/canvases/{c_e_wide_id}/execute",
                        headers=admin_h,
                        json={"version": 1},
                    ).status_code
                    == 403
                )

                # -----------------------------------------------------------
                # 场景 1c（仅升级规则但权限不变）：旧静态报告仍可读取原规则 v1 数值零漂移
                # -----------------------------------------------------------
                _put_policies(ds_a_id, [_full_allow_policy(admin_emp_id)])
                rule_r1 = client.post(
                    "/api/v1/tenant/analysis/rules",
                    headers=admin_h,
                    json={
                        "name": "渠道口径规则",
                        "rule_kind": "value_mapping",
                        "change_note": "v1 映射为华东旧口径",
                        "rules": [{"rule_id": "r1", "source": "east", "target": "华东旧口径"}],
                    },
                )
                assert rule_r1.status_code == 200, rule_r1.text
                rule_id = str(rule_r1.json()["id"])

                c_rule_r = client.post(
                    "/api/v1/tenant/analysis/canvases",
                    headers=admin_h,
                    json={
                        "name": "规则升级画布",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {"id": "s1", "type": "dataset", "config_version": 1, "config": {"dataset_id": ds_a_id}},
                                {
                                    "id": "st1",
                                    "type": "standardize",
                                    "config_version": 1,
                                    "config": {
                                        "column": "channel",
                                        "rule_set_id": rule_id,
                                        "rule_version": 1,
                                        "rules": [{"kind": "exact_map", "mapping": {"east": "华东旧口径"}}],
                                    },
                                },
                            ],
                            "edges": [
                                {
                                    "id": "e1",
                                    "source": "s1",
                                    "source_port": "output",
                                    "target": "st1",
                                    "target_port": "main",
                                    "ordinal": 0,
                                }
                            ],
                        },
                    },
                )
                assert c_rule_r.status_code == 200, c_rule_r.text
                c_rule_id = str(c_rule_r.json()["id"])

                d_rule_r = client.post(
                    "/api/v1/tenant/analysis/derived-datasets",
                    headers=admin_h,
                    json={
                        "name": "规则派生集",
                        "canvas_id": c_rule_id,
                        "canvas_version": 1,
                        "node_id": "st1",
                        "port": "output",
                    },
                )
                assert d_rule_r.status_code == 200, d_rule_r.text
                d_rule_id = str(d_rule_r.json()["id"])
                d_rule_ver = int(d_rule_r.json()["version"])

                c_read_d_rule = client.post(
                    "/api/v1/tenant/analysis/canvases",
                    headers=admin_h,
                    json={
                        "name": "读取规则派生集",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "dr1",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": d_rule_id},
                                }
                            ],
                            "edges": [],
                        },
                    },
                )
                assert c_read_d_rule.status_code == 200, c_read_d_rule.text
                c_read_d_rule_id = str(c_read_d_rule.json()["id"])

                rep_rule_r = client.post(
                    "/api/v1/tenant/analysis/reports",
                    headers=admin_h,
                    json={
                        "title": "规则封版对比报告",
                        "mode": "static",
                        "blocks": [
                            {
                                "block_id": "rb1",
                                "block_type": "canvas_table",
                                "title": "规则口径表",
                                "canvas_id": c_read_d_rule_id,
                                "node_id": "dr1",
                                "port": "output",
                            }
                        ],
                    },
                )
                assert rep_rule_r.status_code == 200, rep_rule_r.text
                rep_rule_id = str(rep_rule_r.json()["id"])
                pub_rule_v1 = client.post(
                    f"/api/v1/tenant/analysis/reports/{rep_rule_id}/publish",
                    headers=admin_h,
                    json={"version": 1, "publish_note": "规则 v1 封版"},
                )
                assert pub_rule_v1.status_code == 200, pub_rule_v1.text
                rule_v1_sha = str(pub_rule_v1.json()["snapshot_sha256"])

                # 升级规则 v1 -> v2、升级画布并刷新派生集至 v2（权限全程不变）
                rule_r2 = client.post(
                    f"/api/v1/tenant/analysis/rules/{rule_id}/versions",
                    headers=admin_h,
                    json={
                        "expected_version": 1,
                        "change_note": "v2 改为华东新口径",
                        "rules": [{"rule_id": "r1", "source": "east", "target": "华东新口径"}],
                    },
                )
                assert rule_r2.status_code == 200, rule_r2.text
                upd_c_rule = client.post(
                    "/api/v1/tenant/analysis/canvases",
                    headers=admin_h,
                    json={
                        "id": c_rule_id,
                        "version": 1,
                        "name": "规则升级画布",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {"id": "s1", "type": "dataset", "config_version": 1, "config": {"dataset_id": ds_a_id}},
                                {
                                    "id": "st1",
                                    "type": "standardize",
                                    "config_version": 1,
                                    "config": {
                                        "column": "channel",
                                        "rule_set_id": rule_id,
                                        "rule_version": 2,
                                        "rules": [{"kind": "exact_map", "mapping": {"east": "华东新口径"}}],
                                    },
                                },
                            ],
                            "edges": [
                                {
                                    "id": "e1",
                                    "source": "s1",
                                    "source_port": "output",
                                    "target": "st1",
                                    "target_port": "main",
                                    "ordinal": 0,
                                }
                            ],
                        },
                    },
                )
                assert upd_c_rule.status_code == 200, upd_c_rule.text
                ref_d_rule = client.post(
                    f"/api/v1/tenant/analysis/derived-datasets/{d_rule_id}/refresh",
                    headers=admin_h,
                    json={"expected_version": d_rule_ver},
                )
                assert ref_d_rule.status_code == 200, ref_d_rule.text

                # 权限未变：读取与导出静态报告 v1 仍应 200 放行，且数值精确保持规则 v1 原值不漂移
                rule_snap_get = client.get(
                    f"/api/v1/tenant/analysis/reports/{rep_rule_id}/snapshots/1",
                    headers=admin_h,
                )
                assert rule_snap_get.status_code == 200, rule_snap_get.text
                rule_snap_body = rule_snap_get.json()
                assert rule_snap_body["snapshot_sha256"] == rule_v1_sha
                rows_v1 = rule_snap_body["frozen_blocks"][0]["rows"]
                assert any(r.get("channel") == "华东旧口径" for r in rows_v1)
                assert not any(r.get("channel") == "华东新口径" for r in rows_v1)

                rule_snap_exp = client.get(
                    f"/api/v1/tenant/analysis/reports/{rep_rule_id}/snapshots/1/export",
                    headers=admin_h,
                    params={"export_format": "json"},
                )
                assert rule_snap_exp.status_code == 200, rule_snap_exp.text
                assert "华东旧口径" in rule_snap_exp.content.decode("utf-8")

                # -----------------------------------------------------------
                # 场景 1d（证据缺失 fail-closed）：剥离历史快照版本依据后，静态快照与嵌套派生均 403 拒绝
                # -----------------------------------------------------------
                eng = create_engine(tenant_db_url, poolclass=NullPool)
                try:
                    with eng.begin() as conn:
                        rep_ev = dict(
                            conn.execute(
                                select(AnalysisReportSnapshot.evidence_json).where(
                                    AnalysisReportSnapshot.report_id == UUID(rep_rule_id),
                                    AnalysisReportSnapshot.publish_version == 1,
                                )
                            ).scalar_one()
                        )
                        tampered_sources = [dict(s) for s in rep_ev["sources"]]
                        tampered_sources[0]["input_version"] = None
                        rep_ev["sources"] = tampered_sources
                        conn.execute(
                            update(AnalysisReportSnapshot)
                            .where(
                                AnalysisReportSnapshot.report_id == UUID(rep_rule_id),
                                AnalysisReportSnapshot.publish_version == 1,
                            )
                            .values(evidence_json=rep_ev)
                        )

                        nested_lin = dict(
                            conn.execute(
                                select(AnalysisDerivedSnapshot.lineage_json).where(
                                    AnalysisDerivedSnapshot.dataset_id == UUID(ds_e_id),
                                    AnalysisDerivedSnapshot.snapshot_version == 1,
                                )
                            ).scalar_one()
                        )
                        tampered_lin_srcs = [dict(s) for s in nested_lin["sources"]]
                        tampered_lin_srcs[0]["input_version"] = None
                        nested_lin["sources"] = tampered_lin_srcs
                        conn.execute(
                            update(AnalysisDerivedSnapshot)
                            .where(
                                AnalysisDerivedSnapshot.dataset_id == UUID(ds_e_id),
                                AnalysisDerivedSnapshot.snapshot_version == 1,
                            )
                            .values(lineage_json=nested_lin)
                        )
                finally:
                    eng.dispose()

                missing_ev_snap = client.get(
                    f"/api/v1/tenant/analysis/reports/{rep_rule_id}/snapshots/1",
                    headers=admin_h,
                )
                assert missing_ev_snap.status_code == 403, missing_ev_snap.text
                missing_ev_nested = client.post(
                    f"/api/v1/tenant/analysis/canvases/{c_read_e_id}/execute",
                    headers=admin_h,
                    json={"version": 1},
                )
                assert missing_ev_nested.status_code == 403, missing_ev_nested.text
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_phase2_toctou_concurrent_source_switch_and_revocation_blocks_publish_and_export(
    platform_admin_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """第二阶段 Astra R2 并发 TOCTOU 回归：
    静态报告发布与可复核导出在计算完成、进入租户写守卫前被另一请求切源（A->B）刷新派生集并撤 A 全权或仅撤 export：
    1. 两条写前路径按本次实际消费的历史快照版本重验，均返回 403 且绝不返回旧业务行（1000/500）；
    2. 拒绝后库中无新增静态快照或导出记录、磁盘无新增导出文件；
    3. 即使 A/B 权限均保留，若写前派生快照版本已并发更新，也以 409 中止并要求重试，不落盘陈旧快照。
    """
    storage_root = tmp_path / "phase2_toctou_r2"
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
            app_instance = create_app(settings=settings)
            tenant_a = sample.tenants["A"]
            tenant_id_str = str(tenant_a.tenant_id)
            tenant_db_url = (
                make_url(platform_url).set(database=tenant_a.database_name).render_as_string(hide_password=False)
            )

            def _db_counts() -> tuple[int, int, int, int]:
                eng = create_engine(tenant_db_url, poolclass=NullPool)
                try:
                    with eng.connect() as conn:
                        snap_cnt = int(conn.execute(select(func.count(AnalysisReportSnapshot.id))).scalar_one())
                        exp_cnt = int(conn.execute(select(func.count(AnalysisExport.id))).scalar_one())
                        ds_cnt = int(conn.execute(select(func.count(AnalysisDataset.id))).scalar_one())
                        derived_snap_cnt = int(
                            conn.execute(select(func.count(AnalysisDerivedSnapshot.id))).scalar_one()
                        )
                        return snap_cnt, exp_cnt, ds_cnt, derived_snap_cnt
                finally:
                    eng.dispose()

            def _count_disk_files() -> int:
                return sum(1 for p in storage_root.rglob("*") if p.is_file())

            with TestClient(app_instance) as client, TestClient(app_instance) as peer_client:
                admin_h = _login(client, username=tenant_a.initial_admin_username, tenant_id=tenant_id_str)
                peer_h = _login(peer_client, username=tenant_a.initial_admin_username, tenant_id=tenant_id_str)
                me_r = client.get("/api/v1/session/me", headers=admin_h)
                assert me_r.status_code == 200, me_r.text
                admin_emp_id = str(me_r.json()["employee"]["employee_id"])

                ds_a = _upload_csv_dataset(
                    client,
                    admin_h,
                    name="TOCTOU源表A",
                    csv_text="channel,month,revenue\neast,2026-01,1000\nwest,2026-01,500\n",
                )
                ds_b = _upload_csv_dataset(
                    client,
                    admin_h,
                    name="TOCTOU源表B",
                    csv_text="channel,month,revenue\neast,2026-01,2000\nwest,2026-01,800\n",
                )
                ds_a_id, ds_b_id = str(ds_a["id"]), str(ds_b["id"])
                ds_vers: dict[str, int] = {ds_a_id: 1, ds_b_id: 1}

                def _put_pol(
                    c: TestClient,
                    h: dict[str, str],
                    ds_id: str,
                    policies: list[dict[str, object]],
                ) -> None:
                    r = c.put(
                        f"/api/v1/tenant/analysis/datasets/{ds_id}/policies",
                        headers=h,
                        json={"version": ds_vers[ds_id], "policies": policies},
                    )
                    assert r.status_code == 200, r.text
                    ds_vers[ds_id] += 1

                def _full_allow() -> dict[str, object]:
                    return {
                        "grantee_type": "employee",
                        "grantee_id": admin_emp_id,
                        "effect": "allow",
                        "row_scope_mode": "all_rows",
                        "allowed_operations": ["read", "run", "edit", "combine", "code", "export"],
                        "model_access_level": "none",
                    }

                def _run_only_allow() -> dict[str, object]:
                    return {
                        "grantee_type": "employee",
                        "grantee_id": admin_emp_id,
                        "effect": "allow",
                        "row_scope_mode": "all_rows",
                        "allowed_operations": ["read", "run", "combine", "code"],
                        "model_access_level": "none",
                    }

                _put_pol(client, admin_h, ds_a_id, [_full_allow()])
                _put_pol(client, admin_h, ds_b_id, [_full_allow()])

                c_src_r = client.post(
                    "/api/v1/tenant/analysis/canvases",
                    headers=admin_h,
                    json={
                        "name": "并发源画布",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {"id": "n1", "type": "dataset", "config_version": 1, "config": {"dataset_id": ds_a_id}}
                            ],
                            "edges": [],
                        },
                    },
                )
                assert c_src_r.status_code == 200, c_src_r.text
                c_src_id = str(c_src_r.json()["id"])
                c_src_ver = 1

                d_r = client.post(
                    "/api/v1/tenant/analysis/derived-datasets",
                    headers=admin_h,
                    json={
                        "name": "并发派生集D",
                        "canvas_id": c_src_id,
                        "canvas_version": c_src_ver,
                        "node_id": "n1",
                        "port": "output",
                    },
                )
                assert d_r.status_code == 200, d_r.text
                ds_d_id = str(d_r.json()["id"])
                ds_vers[ds_d_id] = int(d_r.json()["version"])

                c_down_r = client.post(
                    "/api/v1/tenant/analysis/canvases",
                    headers=admin_h,
                    json={
                        "name": "并发下游画布",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {"id": "d1", "type": "dataset", "config_version": 1, "config": {"dataset_id": ds_d_id}}
                            ],
                            "edges": [],
                        },
                    },
                )
                assert c_down_r.status_code == 200, c_down_r.text
                c_down_id = str(c_down_r.json()["id"])

                rep_r = client.post(
                    "/api/v1/tenant/analysis/reports",
                    headers=admin_h,
                    json={
                        "title": "并发发布测试报告",
                        "mode": "static",
                        "blocks": [
                            {
                                "block_id": "b1",
                                "block_type": "canvas_table",
                                "title": "渠道营收",
                                "canvas_id": c_down_id,
                                "node_id": "d1",
                                "port": "output",
                            }
                        ],
                    },
                )
                assert rep_r.status_code == 200, rep_r.text
                rep_id = str(rep_r.json()["id"])

                def _switch_src_and_refresh(target_ds_id: str) -> None:
                    nonlocal c_src_ver
                    upd = peer_client.post(
                        "/api/v1/tenant/analysis/canvases",
                        headers=peer_h,
                        json={
                            "id": c_src_id,
                            "version": c_src_ver,
                            "name": "并发源画布",
                            "definition": {
                                "schema_version": 2,
                                "nodes": [
                                    {
                                        "id": "n1",
                                        "type": "dataset",
                                        "config_version": 1,
                                        "config": {"dataset_id": target_ds_id},
                                    }
                                ],
                                "edges": [],
                            },
                        },
                    )
                    assert upd.status_code == 200, upd.text
                    c_src_ver = int(upd.json()["version"])
                    ref = peer_client.post(
                        f"/api/v1/tenant/analysis/derived-datasets/{ds_d_id}/refresh",
                        headers=peer_h,
                        json={"expected_version": ds_vers[ds_d_id]},
                    )
                    assert ref.status_code == 200, ref.text
                    ds_vers[ds_d_id] = int(ref.json()["version"])

                class _HttpResp(Protocol):
                    @property
                    def status_code(self) -> int: ...
                    @property
                    def text(self) -> str: ...
                    def json(self) -> dict[str, object]: ...

                def _run_interleaved(
                    *,
                    target_module: ModuleType,
                    action_fn: Callable[[], _HttpResp],
                    new_a_policies: list[dict[str, object]],
                    expected_status: int,
                    expected_code: str,
                    expected_reasons: set[str],
                    on_pause: Callable[[], None] | None = None,
                ) -> None:
                    orig_guard = target_module.enter_tenant_write_guard
                    reached = threading.Event()
                    release = threading.Event()
                    triggered = {"done": False}

                    async def _paused_guard(*args: object, **kwargs: object) -> object:
                        if not triggered["done"]:
                            triggered["done"] = True
                            reached.set()
                            assert release.wait(timeout=15), "并发协调信号超时"
                        return await orig_guard(*args, **kwargs)

                    result_box: dict[str, _HttpResp] = {}

                    def _worker() -> None:
                        result_box["resp"] = action_fn()

                    with monkeypatch.context() as mp:
                        mp.setattr(target_module, "enter_tenant_write_guard", _paused_guard)
                        t = threading.Thread(target=_worker)
                        t.start()
                        assert reached.wait(timeout=15), "请求未进入写前守卫暂停点"
                        try:
                            if on_pause is not None:
                                on_pause()
                            else:
                                # 另一请求把源画布切到 B、刷新派生集 D，并修改 A 的权限
                                _switch_src_and_refresh(ds_b_id)
                                _put_pol(peer_client, peer_h, ds_a_id, new_a_policies)
                            counts_after_pause = _db_counts()
                            files_after_refresh = _count_disk_files()
                        finally:
                            release.set()
                        t.join(timeout=20)
                        assert not t.is_alive(), "并发请求线程未按期结束"

                    resp = result_box["resp"]
                    assert resp.status_code == expected_status, resp.text
                    body = resp.json()
                    assert body.get("code") == expected_code, body
                    detail = body.get("detail")
                    assert isinstance(detail, dict), body
                    assert detail.get("reason") in expected_reasons, body
                    assert "rows" not in body
                    assert "blocks" not in body
                    assert "1000" not in resp.text
                    assert "east" not in resp.text
                    assert _db_counts() == counts_after_pause
                    assert _count_disk_files() == files_after_refresh

                # 1. 静态报告发布写前并发切源到 B + 撤销 A 全部权限 -> 403 且零旧数据/零新快照
                _run_interleaved(
                    target_module=analysis_reports_service,
                    action_fn=lambda: client.post(
                        f"/api/v1/tenant/analysis/reports/{rep_id}/publish",
                        headers=admin_h,
                        json={"version": 1, "publish_note": "并发撤全权不应发布"},
                    ),
                    new_a_policies=[],
                    expected_status=403,
                    expected_code="PERMISSION_DENIED",
                    expected_reasons={
                        "no_matching_policy",
                        "no_matching_allow_policy",
                        "upstream_run_denied",
                        "export_denied",
                    },
                )

                # 还原 A 全权并切回 A 刷新 D
                _put_pol(peer_client, peer_h, ds_a_id, [_full_allow()])
                _switch_src_and_refresh(ds_a_id)

                # 2. 静态报告发布写前并发切源到 B + 仅撤销 A 的 export（保留 run）-> 403 且零旧数据/零新快照
                _run_interleaved(
                    target_module=analysis_reports_service,
                    action_fn=lambda: client.post(
                        f"/api/v1/tenant/analysis/reports/{rep_id}/publish",
                        headers=admin_h,
                        json={"version": 1, "publish_note": "并发撤export不应发布"},
                    ),
                    new_a_policies=[_run_only_allow()],
                    expected_status=403,
                    expected_code="PERMISSION_DENIED",
                    expected_reasons={
                        "no_matching_policy",
                        "operation_not_allowed",
                        "upstream_run_denied",
                        "export_denied",
                    },
                )

                # 还原 A 全权并切回 A 刷新 D
                _put_pol(peer_client, peer_h, ds_a_id, [_full_allow()])
                _switch_src_and_refresh(ds_a_id)

                # 3. 可复核导出写前并发切源到 B + 撤销 A 全部权限 -> 403 且零新导出记录/零磁盘导出文件
                _run_interleaved(
                    target_module=analysis_export_service,
                    action_fn=lambda: client.post(
                        f"/api/v1/tenant/analysis/canvases/{c_down_id}/exports",
                        headers=admin_h,
                        json={"version": 1, "node_id": "d1", "port": "output", "export_format": "csv"},
                    ),
                    new_a_policies=[],
                    expected_status=403,
                    expected_code="PERMISSION_DENIED",
                    expected_reasons={
                        "no_matching_policy",
                        "no_matching_allow_policy",
                        "upstream_run_denied",
                        "export_denied",
                    },
                )

                # 还原 A 全权并切回 A 刷新 D
                _put_pol(peer_client, peer_h, ds_a_id, [_full_allow()])
                _switch_src_and_refresh(ds_a_id)

                # 4. 可复核导出写前并发切源到 B + 仅撤销 A 的 export（保留 run）-> 403 且零新导出记录/零磁盘文件
                _run_interleaved(
                    target_module=analysis_export_service,
                    action_fn=lambda: client.post(
                        f"/api/v1/tenant/analysis/canvases/{c_down_id}/exports",
                        headers=admin_h,
                        json={"version": 1, "node_id": "d1", "port": "output", "export_format": "csv"},
                    ),
                    new_a_policies=[_run_only_allow()],
                    expected_status=403,
                    expected_code="PERMISSION_DENIED",
                    expected_reasons={
                        "no_matching_policy",
                        "operation_not_allowed",
                        "upstream_run_denied",
                        "export_denied",
                    },
                )

                # 还原 A 全权并切回 A 刷新 D
                _put_pol(peer_client, peer_h, ds_a_id, [_full_allow()])
                _switch_src_and_refresh(ds_a_id)

                # 5. 静态报告发布：权限不变但派生集在写前被并发刷新至新版本 -> 409 derived_snapshot_version_changed
                _run_interleaved(
                    target_module=analysis_reports_service,
                    action_fn=lambda: client.post(
                        f"/api/v1/tenant/analysis/reports/{rep_id}/publish",
                        headers=admin_h,
                        json={"version": 1, "publish_note": "并发版本漂移应409重试"},
                    ),
                    new_a_policies=[_full_allow()],
                    expected_status=409,
                    expected_code="OBJECT_VERSION_CONFLICT",
                    expected_reasons={"derived_snapshot_version_changed"},
                )

                # 切回 A 刷新 D
                _switch_src_and_refresh(ds_a_id)

                # 6. 可复核导出：权限不变但派生集在写前被并发刷新至新版本 -> 409 derived_snapshot_version_changed
                _run_interleaved(
                    target_module=analysis_export_service,
                    action_fn=lambda: client.post(
                        f"/api/v1/tenant/analysis/canvases/{c_down_id}/exports",
                        headers=admin_h,
                        json={"version": 1, "node_id": "d1", "port": "output", "export_format": "csv"},
                    ),
                    new_a_policies=[_full_allow()],
                    expected_status=409,
                    expected_code="OBJECT_VERSION_CONFLICT",
                    expected_reasons={"derived_snapshot_version_changed"},
                )

                # 切回 A 刷新 D
                _switch_src_and_refresh(ds_a_id)

                # 7. 派生数据集新建（create_derived_dataset）写前并发切源 + 撤权 -> 403；仅刷新 -> 409
                _run_interleaved(
                    target_module=analysis_derived_service,
                    action_fn=lambda: client.post(
                        "/api/v1/tenant/analysis/derived-datasets",
                        headers=admin_h,
                        json={
                            "name": "并发新建嵌套派生E_撤权",
                            "canvas_id": c_down_id,
                            "canvas_version": 1,
                            "node_id": "d1",
                            "port": "output",
                        },
                    ),
                    new_a_policies=[],
                    expected_status=403,
                    expected_code="PERMISSION_DENIED",
                    expected_reasons={
                        "no_matching_policy",
                        "no_matching_allow_policy",
                        "upstream_run_denied",
                        "run_denied",
                    },
                )
                _put_pol(peer_client, peer_h, ds_a_id, [_full_allow()])
                _switch_src_and_refresh(ds_a_id)
                _run_interleaved(
                    target_module=analysis_derived_service,
                    action_fn=lambda: client.post(
                        "/api/v1/tenant/analysis/derived-datasets",
                        headers=admin_h,
                        json={
                            "name": "并发新建嵌套派生E_漂移",
                            "canvas_id": c_down_id,
                            "canvas_version": 1,
                            "node_id": "d1",
                            "port": "output",
                        },
                    ),
                    new_a_policies=[_full_allow()],
                    expected_status=409,
                    expected_code="OBJECT_VERSION_CONFLICT",
                    expected_reasons={"derived_snapshot_version_changed"},
                )

                # 8. 嵌套派生数据集刷新（refresh_derived_dataset）写前并发切源 + 撤权 -> 403；仅刷新 -> 409
                _switch_src_and_refresh(ds_a_id)
                e_created = client.post(
                    "/api/v1/tenant/analysis/derived-datasets",
                    headers=admin_h,
                    json={
                        "name": "并发刷新嵌套派生E",
                        "canvas_id": c_down_id,
                        "canvas_version": 1,
                        "node_id": "d1",
                        "port": "output",
                    },
                )
                assert e_created.status_code == 200, e_created.text
                ds_e_id = str(e_created.json()["id"])
                ds_e_ver = int(e_created.json()["version"])

                _run_interleaved(
                    target_module=analysis_derived_service,
                    action_fn=lambda: client.post(
                        f"/api/v1/tenant/analysis/derived-datasets/{ds_e_id}/refresh",
                        headers=admin_h,
                        json={"expected_version": ds_e_ver},
                    ),
                    new_a_policies=[],
                    expected_status=403,
                    expected_code="PERMISSION_DENIED",
                    expected_reasons={
                        "no_matching_policy",
                        "no_matching_allow_policy",
                        "upstream_run_denied",
                        "run_denied",
                    },
                )
                _put_pol(peer_client, peer_h, ds_a_id, [_full_allow()])
                _switch_src_and_refresh(ds_a_id)
                _run_interleaved(
                    target_module=analysis_derived_service,
                    action_fn=lambda: client.post(
                        f"/api/v1/tenant/analysis/derived-datasets/{ds_e_id}/refresh",
                        headers=admin_h,
                        json={"expected_version": ds_e_ver},
                    ),
                    new_a_policies=[_full_allow()],
                    expected_status=409,
                    expected_code="OBJECT_VERSION_CONFLICT",
                    expected_reasons={"derived_snapshot_version_changed"},
                )

                # 9. 持久文件数据集写前有效批次 SHA-256 并发变更（input_version 未升版）-> 409 file_batch_sha256_changed
                _switch_src_and_refresh(ds_a_id)

                def _mutate_file_batch_sha256() -> None:
                    eng = create_engine(tenant_db_url, poolclass=NullPool)
                    try:
                        with eng.begin() as conn:
                            conn.execute(
                                update(AnalysisFileBatch)
                                .where(
                                    AnalysisFileBatch.dataset_id == UUID(ds_a_id),
                                    AnalysisFileBatch.status == "active",
                                )
                                .values(source_sha256="f" * 64)
                            )
                    finally:
                        eng.dispose()

                _run_interleaved(
                    target_module=analysis_export_service,
                    action_fn=lambda: client.post(
                        f"/api/v1/tenant/analysis/canvases/{c_src_id}/exports",
                        headers=admin_h,
                        json={"version": c_src_ver, "node_id": "n1", "port": "output", "export_format": "csv"},
                    ),
                    new_a_policies=[_full_allow()],
                    expected_status=409,
                    expected_code="OBJECT_VERSION_CONFLICT",
                    expected_reasons={"file_batch_sha256_changed"},
                    on_pause=_mutate_file_batch_sha256,
                )
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))
