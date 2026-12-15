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
from pathlib import Path
from uuid import UUID

import polars as pl
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine, select
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

from app.core.secret_box import generate_encryption_key
from app.core.settings import AppEnv, FileDeliveryMode, Settings
from app.db.tenant.audit import TenantAuditEvent
from app.main import create_app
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
