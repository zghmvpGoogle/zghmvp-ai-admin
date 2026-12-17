"""第二批交付整改（#409：BL-004 / BL-005 / BL-009B / BL-036）真实 PG18 端到端集成测试。

覆盖核心可验证契约与主审预审边界：
1. BL-004：ai_conclusion 绑定校验、纯定性 unverified 隔离、绑定节点完整同次运行依据（run_id/版本/参数/端口）、
   存量未绑定旧报告安全回读不 500、历史冻结快照只读投影隔离且不篡改冻结原文与 SHA-256、公开分享与导出一致；
2. BL-009B：带必填参数配方画布的报告动态渲染与静态发布真实透传 parameter_values 并固化证据；
   多画布同名参数不同类型冲突禁止共享顶层传参，支持按块级 parameters 独立配置并正确执行；
3. BL-005：双分支画布定时调度未指定目标时执行全部分支并精准报告 node_count，指定目标仅跑单支且 node_count 为子图数；
   写前拦截不存在的 node_id/port；
4. BL-036：超时僵死 running 巡检回收不误杀活跃长任务、不被 limit 截断、回收旧运行不覆写调度更新运行状态；
   提交后 on_deliver 抛异常绝不回滚已提交业务或标失败重发。
"""

from __future__ import annotations

import asyncio
import base64
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from app.core.secret_box import SecretBox, generate_encryption_key
from app.core.settings import AppEnv, FileDeliveryMode, Settings
from app.db.tenant.analysis import (
    AnalysisReport,
    AnalysisReportSnapshot,
    AnalysisSchedule,
    AnalysisScheduleRun,
    AnalysisScheduleRunStatus,
)
from app.main import create_app
from app.modules.analysis import schedules_service, shares_service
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
    token = str(login_r.json()["access_token"])
    enter_r = client.post(
        "/api/v1/session/tenant",
        headers=_auth_headers(token),
        json={"tenant_id": tenant_id},
    )
    assert enter_r.status_code == 200, enter_r.text
    return _auth_headers(str(enter_r.json()["access_token"]))


def _upload_market_csv(client: TestClient, headers: dict[str, str], *, name: str) -> str:
    csv_text = "\n".join(
        [
            "region,brand,price",
            "华东,品牌A,120",
            "华东,品牌B,80",
            "华东,品牌A,200",
            "华南,品牌A,150",
            "华南,品牌B,60",
            "华北,品牌C,300",
        ]
    )
    resp = client.post(
        "/api/v1/tenant/analysis/datasets/file",
        headers=headers,
        json={
            "name": name,
            "original_filename": f"{name}.csv",
            "batch_label": "批次一",
            "xlsx": base64.b64encode(csv_text.encode("utf-8")).decode("ascii"),
            "sheet": "CSV",
            "file_format": "csv",
            "selected_columns": [
                {"index": 1, "name": "region", "kind": "dimension"},
                {"index": 2, "name": "brand", "kind": "dimension"},
                {"index": 3, "name": "price", "kind": "measure"},
            ],
        },
    )
    assert resp.status_code == 200, resp.text
    return str(resp.json()["id"])


def test_delivery_batch2_reports_parameters_dual_branch_and_stale_recovery(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """在真实 PG18 环境下全链路验证第 2 批核心交付整改（BL-004 / BL-005 / BL-009B / BL-036）。"""
    storage_root = tmp_path / "batch2_storage"
    storage_root.mkdir()

    with temporary_platform_database(platform_admin_url) as (_db_name, platform_url):
        sample = asyncio.run(build_golden_sample(platform_url))
        try:
            enc_key = generate_encryption_key()
            settings = Settings(
                app_env=AppEnv.TEST,
                platform_database_url=SecretStr(platform_url),
                migration_database_url=SecretStr(platform_url),
                token_signing_key=SecretStr(secrets.token_hex(32)),
                config_encryption_key=SecretStr(enc_key),
                file_storage_root=storage_root,
                file_delivery_mode=FileDeliveryMode.DIRECT,
            )
            box = SecretBox(enc_key)
            app_instance = create_app(settings=settings)
            tenant_a = sample.tenants["A"]
            tenant_id_str = str(tenant_a.tenant_id)
            tenant_a_db_url = str(make_url(platform_url).set(database=tenant_a.database_name))

            with TestClient(app_instance) as client:
                admin_h = _login(client, username=tenant_a.initial_admin_username, tenant_id=tenant_id_str)
                me_r = client.get("/api/v1/session/me", headers=admin_h)
                assert me_r.status_code == 200
                admin_emp_id = UUID(str(me_r.json()["employee"]["employee_id"]))
                admin_acc_id = UUID(str(me_r.json()["account"]["account_id"]))

                ds_id = _upload_market_csv(client, admin_h, name="区域采价主表")

                # 画布 1：带必填维度参数 cutoff（dimension）的配方画布
                c_dim_r = client.post(
                    "/api/v1/tenant/analysis/canvases",
                    headers=admin_h,
                    json={
                        "name": "按区域筛选配方",
                        "is_recipe": True,
                        "parameters": [{"name": "cutoff", "kind": "dimension"}],
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {"id": "src", "type": "dataset", "config_version": 1, "config": {"dataset_id": ds_id}},
                                {
                                    "id": "flt_region",
                                    "type": "filter",
                                    "config_version": 1,
                                    "config": {"column": "region", "op": "eq", "parameter": "cutoff"},
                                },
                            ],
                            "edges": [
                                {
                                    "id": "e1",
                                    "source": "src",
                                    "source_port": "output",
                                    "target": "flt_region",
                                    "target_port": "main",
                                    "ordinal": 0,
                                }
                            ],
                            "positions": {},
                        },
                    },
                )
                assert c_dim_r.status_code == 200, c_dim_r.text
                c_dim_id = str(c_dim_r.json()["id"])

                # 画布 2：同名参数 cutoff 但类型为 number，用于检验多画布同名参数类型冲突
                c_num_r = client.post(
                    "/api/v1/tenant/analysis/canvases",
                    headers=admin_h,
                    json={
                        "name": "按高价门槛筛选配方",
                        "is_recipe": True,
                        "parameters": [{"name": "cutoff", "kind": "number"}],
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {"id": "src", "type": "dataset", "config_version": 1, "config": {"dataset_id": ds_id}},
                                {
                                    "id": "flt_price",
                                    "type": "filter",
                                    "config_version": 1,
                                    "config": {"column": "price", "op": "ge", "parameter": "cutoff"},
                                },
                            ],
                            "edges": [
                                {
                                    "id": "e1",
                                    "source": "src",
                                    "source_port": "output",
                                    "target": "flt_price",
                                    "target_port": "main",
                                    "ordinal": 0,
                                }
                            ],
                            "positions": {},
                        },
                    },
                )
                assert c_num_r.status_code == 200, c_num_r.text
                c_num_id = str(c_num_r.json()["id"])

                # 画布 3：双分支画布（src -> branch_east 与 src -> branch_south，共 3 个节点）
                c_dual_r = client.post(
                    "/api/v1/tenant/analysis/canvases",
                    headers=admin_h,
                    json={
                        "name": "华东华南双分支画布",
                        "is_recipe": False,
                        "parameters": [],
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {"id": "src", "type": "dataset", "config_version": 1, "config": {"dataset_id": ds_id}},
                                {
                                    "id": "branch_east",
                                    "type": "filter",
                                    "config_version": 1,
                                    "config": {"column": "region", "op": "eq", "value": "华东"},
                                },
                                {
                                    "id": "branch_south",
                                    "type": "filter",
                                    "config_version": 1,
                                    "config": {"column": "region", "op": "eq", "value": "华南"},
                                },
                            ],
                            "edges": [
                                {
                                    "id": "e1",
                                    "source": "src",
                                    "source_port": "output",
                                    "target": "branch_east",
                                    "target_port": "main",
                                    "ordinal": 0,
                                },
                                {
                                    "id": "e2",
                                    "source": "src",
                                    "source_port": "output",
                                    "target": "branch_south",
                                    "target_port": "main",
                                    "ordinal": 0,
                                },
                            ],
                            "positions": {},
                        },
                    },
                )
                assert c_dual_r.status_code == 200, c_dual_r.text
                c_dual_id = str(c_dual_r.json()["id"])

                # =============================================================
                # 1. BL-004：未绑定事实/标题含数值断言拒绝；纯定性隔离为 unverified；
                #    绑定节点记录同次运行号/版本/参数/端口且标注人工编辑文本
                # =============================================================
                bad_fact = client.post(
                    "/api/v1/tenant/analysis/reports",
                    headers=admin_h,
                    json={
                        "title": "未绑定事实结论拒绝",
                        "mode": "dynamic",
                        "blocks": [
                            {
                                "block_id": "b_bad_fact",
                                "block_type": "ai_conclusion",
                                "title": "事实结论",
                                "content": "华东均价显著领先",
                                "conclusion_category": "fact",
                            }
                        ],
                    },
                )
                assert bad_fact.status_code == 422

                bad_title_num = client.post(
                    "/api/v1/tenant/analysis/reports",
                    headers=admin_h,
                    json={
                        "title": "标题含数字假设拒绝",
                        "mode": "dynamic",
                        "blocks": [
                            {
                                "block_id": "b_bad_title",
                                "block_type": "ai_conclusion",
                                "title": "华东预计增长 18%",
                                "content": "渠道拓展势头良好",
                                "conclusion_category": "hypothesis",
                            }
                        ],
                    },
                )
                assert bad_title_num.status_code == 422

                # 创建含纯定性未绑定 hypothesis + 绑定配方画布的 fact 结论 + 数据表的报告
                rep_r = client.post(
                    "/api/v1/tenant/analysis/reports",
                    headers=admin_h,
                    json={
                        "title": "参数化区域复盘报告",
                        "mode": "dynamic",
                        "blocks": [
                            {
                                "block_id": "b_tbl",
                                "block_type": "canvas_table",
                                "title": "区域筛选明细",
                                "canvas_id": c_dim_id,
                                "node_id": "flt_region",
                                "port": "output",
                            },
                            {
                                "block_id": "b_ai_bound",
                                "block_type": "ai_conclusion",
                                "title": "区域样本结论",
                                "content": "华东区域共命中 3 条采价记录",
                                "conclusion_category": "fact",
                                "evidence_note": "基于按区域筛选配方 flt_region 输出",
                                "canvas_id": c_dim_id,
                                "node_id": "flt_region",
                                "port": "output",
                            },
                            {
                                "block_id": "b_ai_hyp",
                                "block_type": "ai_conclusion",
                                "title": "渠道趋势假设",
                                "content": "华东渠道动销走强可能与季节性促销节奏有关",
                                "conclusion_category": "hypothesis",
                            },
                        ],
                    },
                )
                assert rep_r.status_code == 200, rep_r.text
                rep_id = str(rep_r.json()["id"])

                # BL-009B：动态渲染真实透传 parameter_values={"cutoff": "华东"}
                dyn_r = client.post(
                    f"/api/v1/tenant/analysis/reports/{rep_id}/render",
                    headers=admin_h,
                    json={"parameter_values": {"cutoff": "华东"}},
                )
                assert dyn_r.status_code == 200, dyn_r.text
                dyn_blocks = {b["block_id"]: b for b in dyn_r.json()["blocks"]}
                assert dyn_blocks["b_tbl"]["row_count"] == 3
                assert all(row["region"] == "华东" for row in dyn_blocks["b_tbl"]["rows"])

                # 已绑定 ai_conclusion 必带人工手填说明与完整同次运行依据（run_id/版本/参数/端口）
                bound_ev = dyn_blocks["b_ai_bound"]["metric_definition"]["conclusion_evidence"]
                assert bound_ev["authoring_mode"] == "manual_with_bound_node"
                assert bound_ev["verified_by_engine"] is False
                assert UUID(bound_ev["run_id"])
                assert bound_ev["canvas_id"] == c_dim_id
                assert bound_ev["canvas_version"] == 1
                assert bound_ev["node_id"] == "flt_region"
                assert bound_ev["port"] == "output"
                assert bound_ev["parameter_values"] == {"cutoff": "华东"}
                assert "人工编辑文本" in dyn_blocks["b_ai_bound"]["message"]

                # 纯定性未绑定 ai_conclusion 隔离为 unverified，绝非 ok
                assert dyn_blocks["b_ai_hyp"]["status"] == "unverified"
                assert "人工手填未绑定计算依据" in dyn_blocks["b_ai_hyp"]["message"]

                # BL-009B + BL-004：静态封版发布同样透传并固化 parameter_values、block_parameters 与 block_run_ids
                pub_r = client.post(
                    f"/api/v1/tenant/analysis/reports/{rep_id}/publish",
                    headers=admin_h,
                    json={"version": 1, "publish_note": "华东专项封版", "parameter_values": {"cutoff": "华东"}},
                )
                assert pub_r.status_code == 200, pub_r.text
                pub_body = pub_r.json()
                assert pub_body["evidence"]["parameter_values"] == {"cutoff": "华东"}
                assert pub_body["evidence"]["block_parameters"]["b_tbl"] == {"cutoff": "华东"}
                assert pub_body["evidence"]["block_parameters"]["b_ai_bound"] == {"cutoff": "华东"}
                assert UUID(pub_body["evidence"]["block_run_ids"]["b_ai_bound"])
                pub_blocks = {b["block_id"]: b for b in pub_body["frozen_blocks"]}
                assert pub_blocks["b_ai_hyp"]["status"] == "unverified"
                assert (
                    pub_blocks["b_ai_bound"]["metric_definition"]["conclusion_evidence"]["run_id"]
                    == pub_body["evidence"]["block_run_ids"]["b_ai_bound"]
                )

                # 自动定期报告路径与动态/静态路径口径完全一致
                auto_sched_r = client.post(
                    "/api/v1/tenant/analysis/schedules",
                    headers=admin_h,
                    json={
                        "name": "自动报告口径一致性调度",
                        "target_kind": "auto_report",
                        "report_id": rep_id,
                        "trigger_kind": "cron",
                        "cron_expr": "0 8 * * *",
                        "timezone": "Asia/Shanghai",
                        "parameters": {"cutoff": "华东"},
                    },
                )
                assert auto_sched_r.status_code == 200, auto_sched_r.text
                auto_sched_id = str(auto_sched_r.json()["id"])
                trig_auto_r = client.post(
                    f"/api/v1/tenant/analysis/schedules/{auto_sched_id}/trigger",
                    headers=admin_h,
                    json={"idempotency_key": "batch2-auto-rep-001"},
                )
                assert trig_auto_r.status_code == 200, trig_auto_r.text
                assert trig_auto_r.json()["status"] == "pending_review"
                assert trig_auto_r.json()["deduplicated"] is False
                auto_run_id = str(trig_auto_r.json()["id"])
                draft_r = client.get(
                    f"/api/v1/tenant/analysis/schedules/{auto_sched_id}/runs/{auto_run_id}/draft",
                    headers=admin_h,
                )
                assert draft_r.status_code == 200, draft_r.text
                draft_blocks = {b["block_id"]: b for b in draft_r.json()["draft_report_snapshot"]["frozen_blocks"]}
                assert draft_blocks["b_ai_hyp"]["status"] == "unverified"
                assert draft_blocks["b_ai_bound"]["metric_definition"]["conclusion_evidence"]["parameter_values"] == {
                    "cutoff": "华东"
                }

                # =============================================================
                # 2. BL-004 存量兼容：直接写入旧版未绑定 fact 报告和未绑定 status='ok' 冻结快照，
                #    验证回读不 500、动态隔离 unverified、封版 422 阻断、历史快照读取/导出/公开分享均隔离且不改原文
                # =============================================================
                legacy_report_id = uuid4()
                legacy_snap_id = uuid4()
                legacy_sha = "a" * 64
                now_ts = datetime.now(UTC)
                legacy_frozen_raw = [
                    {
                        "block_id": "b_legacy_ok",
                        "block_type": "ai_conclusion",
                        "title": "历史未绑定结论",
                        "status": "ok",
                        "content": "历史手填营收 999 万元",
                        "conclusion_category": "fact",
                    }
                ]
                eng = create_engine(tenant_a_db_url, poolclass=NullPool)
                try:
                    with eng.begin() as conn:
                        conn.execute(
                            sa.insert(AnalysisReport).values(
                                id=legacy_report_id,
                                project_id=None,
                                title="存量旧未绑定报告",
                                description=None,
                                mode="static",
                                blocks_json=[
                                    {
                                        "block_id": "b_legacy_fact",
                                        "block_type": "ai_conclusion",
                                        "title": "旧版事实",
                                        "content": "历史未绑定数值 1234",
                                        "conclusion_category": "fact",
                                        "canvas_id": None,
                                        "node_id": None,
                                    }
                                ],
                                canvas_ids=[],
                                latest_published_version=1,
                                version=1,
                                owner_employee_id=admin_emp_id,
                                created_at=now_ts,
                                updated_at=now_ts,
                            )
                        )
                        conn.execute(
                            sa.insert(AnalysisReportSnapshot).values(
                                id=legacy_snap_id,
                                report_id=legacy_report_id,
                                publish_version=1,
                                publish_note="历史已发布",
                                title="存量旧未绑定报告",
                                frozen_blocks_json=legacy_frozen_raw,
                                evidence_json={"schema_version": 1, "sources": [], "rule_versions": {}},
                                snapshot_sha256=legacy_sha,
                                published_by_account_id=admin_acc_id,
                                published_by_employee_id=admin_emp_id,
                                published_at=now_ts,
                            )
                        )
                finally:
                    eng.dispose()

                # 存量旧报告列表与动态渲染均不 500，且隔离为 unverified
                list_r = client.get("/api/v1/tenant/analysis/reports", headers=admin_h)
                assert list_r.status_code == 200
                assert any(item["id"] == str(legacy_report_id) for item in list_r.json()["items"])

                legacy_dyn = client.post(
                    f"/api/v1/tenant/analysis/reports/{legacy_report_id}/render",
                    headers=admin_h,
                    json={"parameter_values": {}},
                )
                assert legacy_dyn.status_code == 200, legacy_dyn.text
                assert legacy_dyn.json()["blocks"][0]["status"] == "unverified"
                assert "人工手填未绑定计算依据" in legacy_dyn.json()["blocks"][0]["message"]

                # 存量未绑定事实结论禁止再封版发布
                legacy_pub = client.post(
                    f"/api/v1/tenant/analysis/reports/{legacy_report_id}/publish",
                    headers=admin_h,
                    json={"version": 1},
                )
                assert legacy_pub.status_code == 422

                # 历史冻结快照读取、导出（HTML/MD）与公开分享投影均隔离为 unverified，且不篡改数据库原文与 SHA
                snap_r = client.get(
                    f"/api/v1/tenant/analysis/reports/{legacy_report_id}/snapshots/1",
                    headers=admin_h,
                )
                assert snap_r.status_code == 200, snap_r.text
                assert snap_r.json()["snapshot_sha256"] == legacy_sha
                assert snap_r.json()["frozen_blocks"][0]["status"] == "unverified"
                assert "人工手填未绑定计算依据" in snap_r.json()["frozen_blocks"][0]["message"]

                exp_md = client.get(
                    f"/api/v1/tenant/analysis/reports/{legacy_report_id}/snapshots/1/export",
                    headers=admin_h,
                    params={"export_format": "md"},
                )
                assert exp_md.status_code == 200
                assert "人工手填未绑定计算依据" in exp_md.text

                # 核对公开分享投影函数同样隔离为 unverified，并确认数据库原文未被篡改
                eng_chk = create_engine(tenant_a_db_url, poolclass=NullPool)
                try:
                    with Session(eng_chk) as sync_sess:
                        raw_snap = sync_sess.get(AnalysisReportSnapshot, legacy_snap_id)
                        assert raw_snap is not None
                        assert raw_snap.frozen_blocks_json[0]["status"] == "ok"
                        assert raw_snap.snapshot_sha256 == legacy_sha
                        _content_json, public_blocks, _brand_style, _meta = (
                            shares_service._sanitize_report_snapshot_for_public(raw_snap)
                        )
                        assert public_blocks[0].status == "unverified"
                        assert public_blocks[0].message is not None
                        assert "人工手填未绑定计算依据" in public_blocks[0].message
                finally:
                    eng_chk.dispose()

                # =============================================================
                # 3. BL-009B 多画布同名参数不同类型冲突（cutoff: dimension vs number）
                # =============================================================
                conflict_rep_r = client.post(
                    "/api/v1/tenant/analysis/reports",
                    headers=admin_h,
                    json={
                        "title": "跨画布同名异型参数报告",
                        "mode": "dynamic",
                        "blocks": [
                            {
                                "block_id": "b_dim",
                                "block_type": "canvas_table",
                                "title": "维度筛选块",
                                "canvas_id": c_dim_id,
                                "node_id": "flt_region",
                                "port": "output",
                                "parameters": {"cutoff": "华南"},
                            },
                            {
                                "block_id": "b_num",
                                "block_type": "canvas_table",
                                "title": "高价筛选块",
                                "canvas_id": c_num_id,
                                "node_id": "flt_price",
                                "port": "output",
                                "parameters": {"cutoff": 150},
                            },
                        ],
                    },
                )
                assert conflict_rep_r.status_code == 200, conflict_rep_r.text
                conflict_rep_id = str(conflict_rep_r.json()["id"])

                # 报告级共享传入冲突参数 cutoff 必须 422 Fail-Fast
                bad_shared = client.post(
                    f"/api/v1/tenant/analysis/reports/{conflict_rep_id}/render",
                    headers=admin_h,
                    json={"parameter_values": {"cutoff": 150}},
                )
                assert bad_shared.status_code == 422

                # 不传共享冲突参数、按各块独立 block.parameters 执行时两块各按其声明类型精准计算
                ok_split_dyn = client.post(
                    f"/api/v1/tenant/analysis/reports/{conflict_rep_id}/render",
                    headers=admin_h,
                    json={"parameter_values": {}},
                )
                assert ok_split_dyn.status_code == 200, ok_split_dyn.text
                split_blocks = {b["block_id"]: b for b in ok_split_dyn.json()["blocks"]}
                assert split_blocks["b_dim"]["row_count"] == 2
                assert all(r["region"] == "华南" for r in split_blocks["b_dim"]["rows"])
                assert split_blocks["b_num"]["row_count"] == 3
                assert all(float(r["price"]) >= 150 for r in split_blocks["b_num"]["rows"])

                # =============================================================
                # 4. BL-005 双分支定时调度全终端执行与精准 node_count + 写前配置校验
                # =============================================================
                bad_node_sched = client.post(
                    "/api/v1/tenant/analysis/schedules",
                    headers=admin_h,
                    json={
                        "name": "非法节点调度",
                        "target_kind": "canvas_run",
                        "canvas_id": c_dual_id,
                        "trigger_kind": "cron",
                        "cron_expr": "0 9 * * *",
                        "delivery_config": {"node_id": "non_existent_node"},
                    },
                )
                assert bad_node_sched.status_code == 422

                # 未指定目标节点：必须执行 branch_east（3行）和 branch_south（2行）全部终端分支，node_count == 3
                dual_all_r = client.post(
                    "/api/v1/tenant/analysis/schedules",
                    headers=admin_h,
                    json={
                        "name": "双分支全量调度",
                        "target_kind": "canvas_run",
                        "canvas_id": c_dual_id,
                        "trigger_kind": "cron",
                        "cron_expr": "0 9 * * *",
                        "delivery_config": {},
                    },
                )
                assert dual_all_r.status_code == 200, dual_all_r.text
                dual_all_id = str(dual_all_r.json()["id"])
                dual_all_run = client.post(
                    f"/api/v1/tenant/analysis/schedules/{dual_all_id}/trigger",
                    headers=admin_h,
                    json={"idempotency_key": "dual-all-001"},
                )
                assert dual_all_run.status_code == 200, dual_all_run.text
                all_summary = dual_all_run.json()["result_summary"]
                assert all_summary["node_count"] == 3
                assert {t["node_id"] for t in all_summary["executed_targets"]} == {"branch_east", "branch_south"}
                assert all_summary["row_count"] == 5  # 华东 3 行 + 华南 2 行

                # 显式指定单支 branch_east：仅执行 2 节点子图（src + branch_east），node_count == 2 < 3
                dual_single_r = client.post(
                    "/api/v1/tenant/analysis/schedules",
                    headers=admin_h,
                    json={
                        "name": "双分支单支调度",
                        "target_kind": "canvas_run",
                        "canvas_id": c_dual_id,
                        "trigger_kind": "cron",
                        "cron_expr": "0 9 * * *",
                        "delivery_config": {"node_id": "branch_east", "port": "output"},
                    },
                )
                assert dual_single_r.status_code == 200, dual_single_r.text
                dual_single_id = str(dual_single_r.json()["id"])
                dual_single_run = client.post(
                    f"/api/v1/tenant/analysis/schedules/{dual_single_id}/trigger",
                    headers=admin_h,
                    json={"idempotency_key": "dual-single-001"},
                )
                assert dual_single_run.status_code == 200, dual_single_run.text
                single_summary = dual_single_run.json()["result_summary"]
                assert single_summary["node_count"] == 2
                assert len(single_summary["executed_targets"]) == 1
                assert single_summary["executed_targets"][0]["node_id"] == "branch_east"
                assert single_summary["row_count"] == 3

                # =============================================================
                # 5. BL-036：提交后 on_deliver 抛异常不回滚成功终态不重发 +
                #    僵死 running 回收不误杀活跃长任务、不被 limit 截断且不覆写更新运行状态
                # =============================================================
                async def _verify_post_commit_hook_and_stale_sweep() -> None:
                    p_eng = create_async_engine(platform_url, poolclass=NullPool)
                    t_eng = create_async_engine(tenant_a_db_url, poolclass=NullPool)
                    p_sf = async_sessionmaker(p_eng, expire_on_commit=False)
                    t_sf = async_sessionmaker(t_eng, expire_on_commit=False)
                    try:
                        # 5a-0. 冷 identity map 下提交后钩子读取 ORM 字段：
                        # 必须在结束事务前完整加载并脱离 session，
                        # 回调中无活跃事务、可安全读取全部字段且不得触发 MissingGreenlet
                        cold_read_records: list[dict[str, Any]] = []
                        t_sf_expiring = async_sessionmaker(t_eng, expire_on_commit=True)

                        async with p_sf() as p_db_exp, t_sf_expiring() as t_db_exp:

                            async def _inspect_committed_delivery_expiring(
                                sched: AnalysisSchedule,
                                run: AnalysisScheduleRun,
                            ) -> None:
                                assert not t_db_exp.in_transaction()
                                assert not p_db_exp.in_transaction()
                                sched_state = sa.inspect(sched)
                                run_state = sa.inspect(run)
                                assert sched_state is not None
                                assert sched_state.detached is True
                                assert run_state is not None
                                assert run_state.detached is True
                                assert not sched_state.expired_attributes
                                assert not run_state.expired_attributes
                                cold_read_records.append(
                                    {
                                        "mode": "execute_schedule_run_expire_on_commit",
                                        "schedule_id": sched.id,
                                        "schedule_name": sched.name,
                                        "schedule_last_status": sched.last_run_status,
                                        "schedule_delivery_config": dict(sched.delivery_config_json),
                                        "run_id": run.id,
                                        "run_schedule_id": run.schedule_id,
                                        "run_status": run.status,
                                        "run_delivered_at": run.delivered_at,
                                        "run_idempotency_key": run.idempotency_key,
                                        "run_summary": dict(run.result_summary_json),
                                    }
                                )

                            res_cold_ok = await schedules_service.execute_schedule_run(
                                t_db_exp,
                                p_db_exp,
                                tenant_id=tenant_a.tenant_id,
                                schedule_id=UUID(dual_single_id),
                                trigger_source="manual",
                                idempotency_key="post-commit-hook-cold-read-001",
                                box=box,
                                settings=settings,
                                on_deliver=_inspect_committed_delivery_expiring,
                            )
                            assert res_cold_ok.status is AnalysisScheduleRunStatus.SUCCEEDED
                            assert res_cold_ok.delivered_at is not None
                            assert res_cold_ok.deduplicated is False
                            assert "delivery_hook_failed" not in res_cold_ok.result_summary
                            assert "delivery_error_type" not in res_cold_ok.result_summary
                            assert not t_db_exp.in_transaction()
                            assert not p_db_exp.in_transaction()
                            assert len(cold_read_records) == 1
                            assert cold_read_records[0]["schedule_id"] == UUID(dual_single_id)
                            assert cold_read_records[0]["schedule_name"] == "双分支单支调度"
                            assert (
                                cold_read_records[0]["schedule_last_status"]
                                == AnalysisScheduleRunStatus.SUCCEEDED.value
                            )
                            assert cold_read_records[0]["run_id"] == res_cold_ok.id
                            assert cold_read_records[0]["run_schedule_id"] == UUID(dual_single_id)
                            assert cold_read_records[0]["run_status"] == AnalysisScheduleRunStatus.SUCCEEDED.value
                            assert cold_read_records[0]["run_delivered_at"] == res_cold_ok.delivered_at
                            assert cold_read_records[0]["run_idempotency_key"] == "post-commit-hook-cold-read-001"
                            assert cold_read_records[0]["run_summary"]["row_count"] == 3

                        # 直接用全新冷 identity map（expire_on_commit=False 但会话缓存全空）调用提交后钩子，
                        # 同样必须真实查询 PG 并在回滚结束事务前脱离会话、允许回调无事务读取字段且不标记失败
                        async with p_sf() as cold_p_db, t_sf() as cold_t_db:
                            direct_read: list[tuple[UUID, str, UUID, str]] = []

                            async def _inspect_cold_direct(
                                sched: AnalysisSchedule,
                                run: AnalysisScheduleRun,
                            ) -> None:
                                assert not cold_t_db.in_transaction()
                                assert not cold_p_db.in_transaction()
                                sched_state = sa.inspect(sched)
                                run_state = sa.inspect(run)
                                assert sched_state is not None
                                assert sched_state.detached is True
                                assert run_state is not None
                                assert run_state.detached is True
                                assert not sched_state.expired_attributes
                                assert not run_state.expired_attributes
                                direct_read.append((sched.id, sched.name, run.id, run.status))

                            res_cold_direct = await schedules_service._invoke_post_commit_delivery_hook(
                                cold_t_db,
                                cold_p_db,
                                schedule_id=UUID(dual_single_id),
                                run_id=res_cold_ok.id,
                                actor_ctx=None,
                                committed_item=res_cold_ok,
                                on_deliver=_inspect_cold_direct,
                            )
                            assert res_cold_direct.status is AnalysisScheduleRunStatus.SUCCEEDED
                            assert "delivery_hook_failed" not in res_cold_direct.result_summary
                            assert not cold_t_db.in_transaction()
                            assert not cold_p_db.in_transaction()
                            assert direct_read == [
                                (
                                    UUID(dual_single_id),
                                    "双分支单支调度",
                                    res_cold_ok.id,
                                    AnalysisScheduleRunStatus.SUCCEEDED.value,
                                )
                            ]

                        # 5a. 提交后 on_deliver 失败不得把已提交业务标失败或重发
                        hook_calls = 0

                        async def _failing_post_commit_hook(
                            _sched: AnalysisSchedule,
                            _run: AnalysisScheduleRun,
                        ) -> None:
                            nonlocal hook_calls
                            hook_calls += 1
                            raise RuntimeError("SECRET_WEBHOOK_TOKEN_LEAK_409")

                        async with p_sf() as p_db, t_sf() as t_db:
                            res_first = await schedules_service.execute_schedule_run(
                                t_db,
                                p_db,
                                tenant_id=tenant_a.tenant_id,
                                schedule_id=UUID(dual_single_id),
                                trigger_source="manual",
                                idempotency_key="post-commit-hook-fail-001",
                                box=box,
                                settings=settings,
                                on_deliver=_failing_post_commit_hook,
                            )
                            assert res_first.status is AnalysisScheduleRunStatus.SUCCEEDED
                            assert res_first.delivered_at is not None
                            assert res_first.deduplicated is False
                            assert res_first.result_summary.get("delivery_hook_failed") is True
                            assert res_first.result_summary.get("delivery_error_type") == "RuntimeError"
                            assert "SECRET_WEBHOOK_TOKEN_LEAK_409" not in str(res_first.result_summary)
                            assert hook_calls == 1

                            # 同幂等键重放必须直接命中 deduplicated=True，绝不重算、绝不重发
                            res_replay = await schedules_service.execute_schedule_run(
                                t_db,
                                p_db,
                                tenant_id=tenant_a.tenant_id,
                                schedule_id=UUID(dual_single_id),
                                trigger_source="manual",
                                idempotency_key="post-commit-hook-fail-001",
                                box=box,
                                settings=settings,
                                on_deliver=_failing_post_commit_hook,
                            )
                            assert res_replay.id == res_first.id
                            assert res_replay.deduplicated is True
                            assert res_replay.status is AnalysisScheduleRunStatus.SUCCEEDED
                            assert hook_calls == 1

                        # 5b. 巡检回收：3 条更早的活跃长任务（心跳新鲜）+ 1 条靠后的僵死任务，
                        # 且该僵死任务的父调度已存在一条更新的 SUCCEEDED 运行。
                        # 用 limit=2 校验：活跃长任务不挡路、不被误杀、僵死行被回收且不覆盖父调度更新的 SUCCEEDED 状态！
                        base_now = datetime(2026, 12, 17, 12, 0, 0, tzinfo=UTC)
                        stale_run_id = uuid4()
                        active_ids = [uuid4(), uuid4(), uuid4()]
                        newer_run_id = uuid4()
                        async with t_sf() as t_db:
                            for idx, aid in enumerate(active_ids):
                                t_db.add(
                                    AnalysisScheduleRun(
                                        id=aid,
                                        schedule_id=UUID(dual_all_id),
                                        idempotency_key=f"active-long-{idx}",
                                        trigger_source="manual",
                                        status=AnalysisScheduleRunStatus.RUNNING.value,
                                        attempt_count=1,
                                        started_at=base_now - timedelta(seconds=900 - idx * 10),
                                        created_at=base_now - timedelta(seconds=905 - idx * 10),
                                        result_summary_json={
                                            "heartbeat_at": (base_now - timedelta(seconds=15)).isoformat()
                                        },
                                    )
                                )
                            t_db.add(
                                AnalysisScheduleRun(
                                    id=stale_run_id,
                                    schedule_id=UUID(dual_single_id),
                                    idempotency_key="stale-older-run-001",
                                    trigger_source="manual",
                                    status=AnalysisScheduleRunStatus.RUNNING.value,
                                    attempt_count=1,
                                    started_at=base_now - timedelta(seconds=700),
                                    created_at=base_now - timedelta(seconds=701),
                                    result_summary_json={
                                        "heartbeat_at": (base_now - timedelta(seconds=420)).isoformat()
                                    },
                                )
                            )
                            t_db.add(
                                AnalysisScheduleRun(
                                    id=newer_run_id,
                                    schedule_id=UUID(dual_single_id),
                                    idempotency_key="newer-ok-run-001",
                                    trigger_source="manual",
                                    status=AnalysisScheduleRunStatus.SUCCEEDED.value,
                                    attempt_count=1,
                                    started_at=base_now - timedelta(seconds=60),
                                    finished_at=base_now - timedelta(seconds=50),
                                    delivered_at=base_now - timedelta(seconds=50),
                                    created_at=base_now - timedelta(seconds=61),
                                    result_summary_json={"delivery_count": 1},
                                )
                            )
                            sched_single = await t_db.get(AnalysisSchedule, UUID(dual_single_id))
                            assert sched_single is not None
                            sched_single.last_run_status = AnalysisScheduleRunStatus.SUCCEEDED.value
                            sched_single.last_run_at = base_now - timedelta(seconds=50)
                            await t_db.commit()

                            recovered = await schedules_service.recover_stale_running_schedule_runs_in_tx(
                                t_db,
                                now=base_now,
                                stale_running_timeout_seconds=300,
                                limit=2,
                            )
                            await t_db.commit()
                            assert recovered == 1

                            stale_after = await t_db.get(AnalysisScheduleRun, stale_run_id)
                            assert stale_after is not None
                            assert stale_after.status == AnalysisScheduleRunStatus.FAILED.value
                            assert stale_after.error_code == "stale_running_timeout"
                            assert stale_after.result_summary_json.get("stale_recovered") is True

                            # 3 条续约中的活跃长任务全数保持 running，未被误杀
                            for aid in active_ids:
                                act = await t_db.get(AnalysisScheduleRun, aid)
                                assert act is not None
                                assert act.status == AnalysisScheduleRunStatus.RUNNING.value

                            # 父调度因存在更新的 newer_run_id，last_run_status 严禁被旧僵死行覆盖
                            sched_after = await t_db.get(AnalysisSchedule, UUID(dual_single_id))
                            assert sched_after is not None
                            assert sched_after.last_run_status == AnalysisScheduleRunStatus.SUCCEEDED.value
                    finally:
                        await p_eng.dispose()
                        await t_eng.dispose()

                asyncio.run(_verify_post_commit_hook_and_stale_sweep())
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))
