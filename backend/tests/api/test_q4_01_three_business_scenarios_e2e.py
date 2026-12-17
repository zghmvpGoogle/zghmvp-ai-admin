"""Q4-01（#389）合成市场采价、地推采集、渠道销售三大核心业务场景端到端 API 验收测试。

严格遵守零真实模型外发（`FunctionModel` 经 `app.state.ai_inner_model_builder` 注入）、
零触碰真实业务库（临时独立 PG18 平台库/租户库/外部只读库）、零密钥泄露与临时本地表格零落盘红线：
1. 场景一 · 合成市场采价：
   - 无部门/工号列两批门店报价（批次 A：R1/甲/10、R2/甲/20；批次 B：R1/甲/10、R3/乙/30）同时验证
     临时本地表格零落盘路径与显式保存持久文件集（含批次追加、交换城市/品牌列序不变性）；
   - 按采集编号去重保留 3 条，精确核对按记录均价 = 20.0、按门店等权均价 = 22.5（甲 15、乙 30）；
   - 扩展多区域数据：华东降价时自主探索基于真实中间执行结果动态构建华东下钻分支、经 NDJSON 流式推进
     并支持人工暂停与撤销（正式画布零改动，外发报文零真实表头/列名/分组值）；
   - 提问「门店覆盖率」触发缺失目标门店全集分母澄清；
   - 后端可复核 Excel/CSV 导出、源数据重算复核一致与撤权后立即拒绝下载。
2. 场景二 · 合成地推采集：
   - 多批次地推文件显式保存、批次追加、重复内容冲突（409）与画布 `UniqueNode` 重复键诊断提示；
   - Q56 可选经办匹配全量边界：保留前导零工号 `001` 精确匹配、金额合计 = 60.0、未匹配行「乙」保留不丢弃、
     调岗标注「当前主部门」（`matched_current_primary_department`）不冒充历史、同名部门阻断防倍增、
     右表重复键阻断防倍增、无组织读权拒绝隐式查库（403）、匹配部门绝不扩权；
   - 自然语言带条件提问与多轮追问完成筛选/标准化规则集/汇总闭环（外发零原始常量）。
3. 场景三 · 合成渠道销售：
   - 无部门外部只读 PG 渠道销售表五级授权：华东业务键限行（看不到华南任何行与统计贡献）、
     字段隐藏（`secret_margin` 物理不可见）与脱敏（`dealer_phone` 强制脱敏）；
   - 复杂跨源关联对比先零模型调用返回待确认方案大纲（Q18），确认后生成可执行差异提案；
   - 四档按需调用（`summary` 零明细、`sample` 严脱敏）、主备切换实时重验成功与停用备选后立停（零备选调用）、
     提案版本过期与撤权立即拒绝且不回传隐藏元数据；
   - `GET /api/v1/tenant/analysis/model-access-records`（本人+审核员）与 `CalculationEvidenceRef` 全链路可追溯。
"""

from __future__ import annotations

import asyncio
import base64
import csv
import io
import json
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import openpyxl
import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models import Model
from pydantic_ai.models.function import AgentInfo
from pydantic_ai.usage import RequestUsage
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

from app.ai.gateway import ResolvedModelTarget
from app.auth.permissions import (
    AI_ASSISTANT_USE,
    ANALYSIS_CANVAS_EXECUTE,
    ANALYSIS_CANVAS_MANAGE,
    ANALYSIS_CANVAS_READ,
    ANALYSIS_DATASET_READ,
    AUDIT_LOG_READ,
    ORG_DEPARTMENT_READ,
    USER_EMPLOYEE_READ,
)
from app.core.ai_deps import get_ai_inner_model_builder
from app.core.config_registry import ANALYSIS_MODEL_ACCESS_LEVELS_KEY
from app.db.ai_enums import AiProviderCode
from app.db.tenant.files import StoredFile
from app.db.tenant.rbac import EmployeeRoleAssignment, Role, RolePermission, TenantDataScopeType
from app.main import create_app
from tests.ai_overrides import set_ai_override
from tests.api.test_ai_chat_confirmations_and_retention_api import (
    _auth,
    _build_settings,
    _login_tenant,
    _make_streaming_model,
    _parse_sse_events,
    _seed_ai_chat_route,
)
from tests.api.test_analysis_chat import ANALYSIS, CHAT, set_tenant_model_tier_grants
from tests.api.test_data_sources import _temporary_external_pg_db
from tests.api.test_q2_03_dynamic_branch_from_intermediate_results_api import (
    _build_regional_price_csv,
    _extract_autonomous_ctx_and_assert_clean_egress,
)
from tests.api.test_q2_04_live_stream_and_human_controls_api import _parse_ndjson
from tests.api.test_q2_05_nl_conditional_proposals_api import _build_ops_from_nl_hints
from tests.api.test_q2_09_fallback_recheck_and_revocation_api import (
    _seed_primary_backup_v5_route,
    _set_tenant_setting,
)
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import (
    GOLDEN_ACCOUNT_PASSWORD,
    build_golden_sample,
    cleanup_golden_sample,
)

RECORDS_URL = f"{ANALYSIS}/model-access-records"


def _b64(text_content: str) -> str:
    return base64.b64encode(text_content.encode("utf-8")).decode("ascii")


def _edge(
    source: str,
    target: str,
    *,
    source_port: str = "output",
    target_port: str = "main",
    ordinal: int = 0,
) -> dict[str, object]:
    return {
        "id": f"e_{source}_{source_port}_{target}_{target_port}_{ordinal}",
        "source": source,
        "source_port": source_port,
        "target": target,
        "target_port": target_port,
        "ordinal": ordinal,
    }


def _grant_role(
    tenant_db_url: str,
    *,
    employee_id: UUID,
    department_id: UUID,
    permission_codes: list[str],
    data_scope_type: TenantDataScopeType = TenantDataScopeType.DEPARTMENT,
) -> UUID:
    engine = create_engine(tenant_db_url, poolclass=NullPool)
    role_id = uuid4()
    try:
        with engine.begin() as conn:
            conn.execute(
                sa.insert(Role).values(
                    id=role_id,
                    code=f"q401_{role_id.hex[:8]}",
                    name=f"Q401角色_{role_id.hex[:6]}",
                    is_builtin=False,
                    data_scope_type=data_scope_type.value,
                    version=1,
                )
            )
            for perm in permission_codes:
                conn.execute(sa.insert(RolePermission).values(role_id=role_id, permission_code=perm))
            conn.execute(
                sa.insert(EmployeeRoleAssignment).values(
                    id=uuid4(),
                    employee_id=employee_id,
                    role_id=role_id,
                    department_id=department_id,
                )
            )
            conn.execute(text("UPDATE policy_version SET version = version + 1"))
    finally:
        engine.dispose()
    return role_id


def _clear_employee_roles(tenant_db_url: str, employee_ids: list[UUID]) -> None:
    engine = create_engine(tenant_db_url, poolclass=NullPool)
    try:
        with engine.begin() as conn:
            conn.execute(sa.delete(EmployeeRoleAssignment).where(EmployeeRoleAssignment.employee_id.in_(employee_ids)))
            conn.execute(text("UPDATE policy_version SET version = version + 1"))
    finally:
        engine.dispose()


def _dual_branch_market_plan(source_nodes: list[dict[str, object]], upstream_node_id: str) -> dict[str, object]:
    """市场采价双分支金标准画布：去重 -> 记录均价（20.0）& 先按门店平均再等权平均（22.5）。"""
    edges: list[dict[str, object]] = []
    if len(source_nodes) == 2:
        edges.append(_edge(str(source_nodes[0]["id"]), "u_all", ordinal=0))
        edges.append(_edge(str(source_nodes[1]["id"]), "u_all", ordinal=1))
        extra_nodes: list[dict[str, object]] = [{"id": "u_all", "type": "union", "config_version": 1, "config": {}}]
        dedup_src = "u_all"
    else:
        extra_nodes = []
        dedup_src = upstream_node_id
    return {
        "schema_version": 2,
        "nodes": [
            *source_nodes,
            *extra_nodes,
            {
                "id": "dedup",
                "type": "deduplicate",
                "config_version": 1,
                "config": {"keys": ["collect_id"], "order_by": "collect_id", "descending": False},
            },
            {
                "id": "agg_record",
                "type": "aggregate",
                "config_version": 1,
                "config": {
                    "groups": [],
                    "measures": [
                        {"op": "count", "column": None, "alias": "quote_cnt"},
                        {"op": "avg", "column": "price", "alias": "record_avg"},
                    ],
                },
            },
            {
                "id": "agg_store",
                "type": "aggregate",
                "config_version": 1,
                "config": {
                    "groups": ["store"],
                    "measures": [{"op": "avg", "column": "price", "alias": "store_avg"}],
                },
            },
            {
                "id": "agg_eq",
                "type": "aggregate",
                "config_version": 1,
                "config": {
                    "groups": [],
                    "measures": [{"op": "avg", "column": "store_avg", "alias": "equal_weight_avg"}],
                },
            },
        ],
        "edges": [
            *edges,
            _edge(dedup_src, "dedup"),
            _edge("dedup", "agg_record"),
            _edge("dedup", "agg_store"),
            _edge("agg_store", "agg_eq"),
        ],
    }


def _storage_file_count(storage_root: Path) -> int:
    if not storage_root.exists():
        return 0
    return sum(1 for p in storage_root.rglob("*") if p.is_file())


def test_scenario_1_synthetic_market_pricing_e2e(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """场景一：市场采价双路径均价 20/22.5、列序不变、华东价降动态分支、覆盖率澄清、可复核导出与撤权拒载。"""
    with temporary_platform_database(platform_admin_url) as (_, url):
        sample = asyncio.run(build_golden_sample(url))
        tenant = sample.tenants["A"]
        tenant_db_url = make_url(url).set(database=tenant.database_name).render_as_string(hide_password=False)
        settings = _build_settings(url, tmp_path)
        model_id = asyncio.run(_seed_ai_chat_route(url, enc_key=settings.config_encryption_key.get_secret_value()))

        zhao_id = sample.accounts["赵磊"].employee_ids_by_tenant["A"]
        _clear_employee_roles(tenant_db_url, [zhao_id])
        _grant_role(
            tenant_db_url,
            employee_id=zhao_id,
            department_id=tenant.departments["sales_1"],
            permission_codes=[
                ANALYSIS_DATASET_READ,
                ANALYSIS_CANVAS_READ,
                ANALYSIS_CANVAS_MANAGE,
                ANALYSIS_CANVAS_EXECUTE,
                AI_ASSISTANT_USE,
            ],
        )

        # 自主探索核准模型：基于真实中间执行结果动态决定向「最低均价区域（华东）」建过滤下钻分支
        autonomous_captured_ctxs: list[dict[str, Any]] = []

        def _decide_dynamic_branch(messages: list[ModelMessage], info: AgentInfo) -> dict[str, Any]:
            ctx = _extract_autonomous_ctx_and_assert_clean_egress(
                messages,
                info,
                extra_forbidden=("甲", "乙", "星辰", "批次A", "批次B"),
            )
            autonomous_captured_ctxs.append(ctx)
            completed = ctx.get("completed_steps") or []
            done_kinds = {str(s.get("action_kind") or "") for s in completed if isinstance(s, dict)}
            src = ctx["sources"][0]
            root_code = str(src["root"])
            cols: dict[str, str] = src["columns"]
            dim_codes = [c for c, role in cols.items() if role == "dimension"]
            time_codes = [c for c, role in cols.items() if role == "time_dimension"]
            meas_codes = [c for c, role in cols.items() if role == "measure"]
            region_code = dim_codes[0]
            period_code = time_codes[0] if time_codes else dim_codes[1]
            price_code = meas_codes[0]

            if "add_summary" not in done_kinds:
                return {
                    "action_kind": "add_summary",
                    "source_node": root_code,
                    "group_by": [region_code, period_code],
                    "measure_columns": [price_code],
                    "agg_op": "avg",
                    "rationale": f"先按 {region_code}、{period_code} 汇总 {price_code} 均价以实测各区变化。",
                }
            if "add_filter" not in done_kinds:
                exec_ev: list[dict[str, Any]] = list(ctx.get("execution_evidence") or ())
                agg_ev = next(ev for ev in exec_ev if ev["node_kind"] == "aggregate")
                by_region: dict[str, list[tuple[str, float]]] = {}
                for grp in agg_ev["groups"]:
                    kv = grp["key_values"]
                    r_code = str(kv[region_code])
                    p_code = str(kv[period_code])
                    m_val = float(next(iter(grp["metrics"].values())))
                    by_region.setdefault(r_code, []).append((p_code, m_val))
                assert len(by_region) >= 2
                worst_vcode: str | None = None
                worst_ratio = 0.0
                for r_code, series in by_region.items():
                    s_sorted = sorted(series, key=lambda pair: pair[0])
                    ratio = (s_sorted[-1][1] - s_sorted[0][1]) / s_sorted[0][1]
                    if ratio < worst_ratio:
                        worst_ratio = ratio
                        worst_vcode = r_code
                assert worst_vcode is not None
                assert worst_ratio < -0.25
                return {
                    "action_kind": "add_filter",
                    "source_node": root_code,
                    "filter_column": region_code,
                    "filter_op": "eq",
                    "filter_value_code": worst_vcode,
                    "rationale": (
                        f"实测 {region_code}={worst_vcode} 均价显著下滑"
                        f"（变化率 {worst_ratio * 100:.1f}%），动态构建该区域下钻筛选分支。"
                    ),
                }
            return {
                "action_kind": "synthesize_findings",
                "rationale": "动态下钻分支构建完成。",
                "proposed_findings": [
                    {
                        "category": "statistical_finding",
                        "title": "实测均价显著下跌区域已定位",
                        "detail": "依据隔离引擎实测中间结果完成下钻分支。",
                        "confidence": "high",
                    }
                ],
            }

        def _chat_respond(_messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
            raise AssertionError("缺失分母澄清场景必须零模型调用直接返回澄清")

        def _inner_builder(_target: ResolvedModelTarget, _timeout: float) -> tuple[Model, None]:
            # 根据消息格式分流：自主探索走 FunctionModel，对话澄清零调用保护
            def _dispatch(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
                is_auto = any(
                    isinstance(getattr(p, "content", None), str) and '"autonomous_context"' in str(p.content)
                    for m in messages
                    for p in getattr(m, "parts", ())
                )
                if is_auto:
                    decision = _decide_dynamic_branch(messages, info)
                    tools = list(info.output_tools or ())
                    if tools:
                        return ModelResponse(
                            parts=[ToolCallPart(tool_name=tools[0].name, args=decision, tool_call_id="call_q401")],
                            usage=RequestUsage(input_tokens=300, output_tokens=120),
                        )
                    return ModelResponse(
                        parts=[TextPart(str(decision))],
                        usage=RequestUsage(input_tokens=300, output_tokens=120),
                    )
                return _chat_respond(messages, info)

            return _make_streaming_model(_dispatch), None

        app = create_app(settings=settings)
        set_ai_override(app, get_ai_inner_model_builder, _inner_builder)

        t_engine = create_engine(tenant_db_url, poolclass=NullPool)
        try:
            with TestClient(app, base_url="https://testserver") as client:
                admin_hdr = _auth(
                    _login_tenant(
                        client,
                        username=tenant.initial_admin_username,
                        password=GOLDEN_ACCOUNT_PASSWORD,
                        tenant_id=tenant.tenant_id,
                    )
                )
                zhao_hdr = _auth(
                    _login_tenant(
                        client,
                        username=sample.accounts["赵磊"].username,
                        password=GOLDEN_ACCOUNT_PASSWORD,
                        tenant_id=tenant.tenant_id,
                    )
                )
                set_tenant_model_tier_grants(client, admin_hdr, {model_id: "summary"})

                # --- 1A. 两批无部门/工号列门店报价：临时本地文件零落盘路径（批次 B 交换 city/brand 列序） ---
                batch_a_csv = "collect_id,city,brand,store,price\nR1,华东,星辰,甲,10\nR2,华东,星辰,甲,20\n"
                batch_b_reordered_csv = "brand,city,collect_id,price,store\n星辰,华东,R1,10,甲\n星辰,华东,R3,30,乙\n"

                disk_before = _storage_file_count(settings.file_storage_root)
                with t_engine.connect() as conn:
                    stored_before = int(conn.execute(sa.select(sa.func.count(StoredFile.id))).scalar_one())

                temp_plan = _dual_branch_market_plan(
                    [
                        {
                            "id": "xls_a",
                            "type": "excel",
                            "config_version": 1,
                            "config": {
                                "columns": {
                                    "collect_id": "dimension",
                                    "city": "dimension",
                                    "brand": "dimension",
                                    "store": "dimension",
                                    "price": "measure",
                                }
                            },
                        },
                        {
                            "id": "xls_b",
                            "type": "excel",
                            "config_version": 1,
                            "config": {
                                "columns": {
                                    "brand": "dimension",
                                    "city": "dimension",
                                    "collect_id": "dimension",
                                    "price": "measure",
                                    "store": "dimension",
                                }
                            },
                        },
                    ],
                    upstream_node_id="u_all",
                )
                c_temp = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=zhao_hdr,
                    json={"name": "临时市场双批对比画布", "definition": temp_plan},
                )
                assert c_temp.status_code == 200, c_temp.text
                c_temp_id = str(c_temp.json()["id"])

                run_id_temp = str(uuid4())
                tkt_a = client.post(
                    f"{ANALYSIS}/excel/inspect",
                    headers=zhao_hdr,
                    json={
                        "run_id": run_id_temp,
                        "node_id": "xls_a",
                        "xlsx": _b64(batch_a_csv),
                        "sheet": "CSV",
                        "header": 1,
                        "selected_columns": [
                            {"index": 1, "name": "collect_id", "kind": "dimension"},
                            {"index": 2, "name": "city", "kind": "dimension"},
                            {"index": 3, "name": "brand", "kind": "dimension"},
                            {"index": 4, "name": "store", "kind": "dimension"},
                            {"index": 5, "name": "price", "kind": "measure"},
                        ],
                    },
                )
                assert tkt_a.status_code == 200, tkt_a.text
                tkt_b = client.post(
                    f"{ANALYSIS}/excel/inspect",
                    headers=zhao_hdr,
                    json={
                        "run_id": run_id_temp,
                        "node_id": "xls_b",
                        "xlsx": _b64(batch_b_reordered_csv),
                        "sheet": "CSV",
                        "header": 1,
                        "selected_columns": [
                            {"index": 1, "name": "brand", "kind": "dimension"},
                            {"index": 2, "name": "city", "kind": "dimension"},
                            {"index": 3, "name": "collect_id", "kind": "dimension"},
                            {"index": 4, "name": "price", "kind": "measure"},
                            {"index": 5, "name": "store", "kind": "dimension"},
                        ],
                    },
                )
                assert tkt_b.status_code == 200, tkt_b.text

                r_temp_exec = client.post(
                    f"{ANALYSIS}/canvases/{c_temp_id}/execute",
                    headers=zhao_hdr,
                    json={
                        "version": 1,
                        "run_id": run_id_temp,
                        "excel_inputs": {
                            "xls_a": tkt_a.json()["ticket"],
                            "xls_b": tkt_b.json()["ticket"],
                        },
                    },
                )
                assert r_temp_exec.status_code == 200, r_temp_exec.text
                temp_nodes = {n["node_id"]: n for n in r_temp_exec.json()["nodes"]}
                assert temp_nodes["dedup"]["row_count"] == 3
                assert temp_nodes["agg_record"]["rows"] == [{"quote_cnt": 3, "record_avg": pytest.approx(20.0)}]
                assert {r["store"]: r["store_avg"] for r in temp_nodes["agg_store"]["rows"]} == {
                    "甲": pytest.approx(15.0),
                    "乙": pytest.approx(30.0),
                }
                assert temp_nodes["agg_eq"]["rows"] == [{"equal_weight_avg": pytest.approx(22.5)}]

                # 强断言：临时本地文件服务端零落盘（磁盘文件数与 StoredFile 行数均零增长）
                assert _storage_file_count(settings.file_storage_root) == disk_before
                with t_engine.connect() as conn:
                    assert int(conn.execute(sa.select(sa.func.count(StoredFile.id))).scalar_one()) == stored_before

                # --- 1B. 显式保存持久文件集 + 追加交换列序的批次 B + 双分支验证 20.0 / 22.5 ---
                ds_r = client.post(
                    f"{ANALYSIS}/datasets/file",
                    headers=admin_hdr,
                    json={
                        "name": "市场采价两批持久集",
                        "original_filename": "batch_a.csv",
                        "batch_label": "批次A",
                        "xlsx": _b64(batch_a_csv),
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": [
                            {"index": 1, "name": "collect_id", "kind": "dimension"},
                            {"index": 2, "name": "city", "kind": "dimension"},
                            {"index": 3, "name": "brand", "kind": "dimension"},
                            {"index": 4, "name": "store", "kind": "dimension"},
                            {"index": 5, "name": "price", "kind": "measure"},
                        ],
                    },
                )
                assert ds_r.status_code == 200, ds_r.text
                market_ds_id = str(ds_r.json()["id"])

                append_r = client.post(
                    f"{ANALYSIS}/datasets/{market_ds_id}/batches",
                    headers=admin_hdr,
                    json={
                        "expected_version": int(ds_r.json()["version"]),
                        "original_filename": "batch_b_reordered.csv",
                        "batch_label": "批次B",
                        "xlsx": _b64(batch_b_reordered_csv),
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": [
                            {"index": 1, "name": "brand", "kind": "dimension"},
                            {"index": 2, "name": "city", "kind": "dimension"},
                            {"index": 3, "name": "collect_id", "kind": "dimension"},
                            {"index": 4, "name": "price", "kind": "measure"},
                            {"index": 5, "name": "store", "kind": "dimension"},
                        ],
                    },
                )
                assert append_r.status_code == 200, append_r.text
                ds_ver_after_append = int(append_r.json()["version"])

                # 授权赵磊读取/运行/导出持久集
                pol_r = client.put(
                    f"{ANALYSIS}/datasets/{market_ds_id}/policies",
                    headers=admin_hdr,
                    json={
                        "version": ds_ver_after_append,
                        "policies": [
                            {
                                "grantee_type": "employee",
                                "grantee_id": str(zhao_id),
                                "effect": "allow",
                                "row_scope_mode": "all_rows",
                                "allowed_operations": ["read", "run", "combine", "export"],
                                "model_access_level": "summary",
                            }
                        ],
                    },
                )
                assert pol_r.status_code == 200, pol_r.text
                ds_ver_pol = int(
                    client.get(f"{ANALYSIS}/datasets/{market_ds_id}/policies", headers=admin_hdr).json()["version"]
                )

                persist_plan = _dual_branch_market_plan(
                    [{"id": "src", "type": "dataset", "config_version": 1, "config": {"dataset_id": market_ds_id}}],
                    upstream_node_id="src",
                )
                c_persist = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=zhao_hdr,
                    json={"name": "持久市场双分支画布", "definition": persist_plan},
                )
                assert c_persist.status_code == 200, c_persist.text
                c_persist_id = str(c_persist.json()["id"])

                r_persist_exec = client.post(
                    f"{ANALYSIS}/canvases/{c_persist_id}/execute",
                    headers=zhao_hdr,
                    json={"version": 1, "run_id": str(uuid4())},
                )
                assert r_persist_exec.status_code == 200, r_persist_exec.text
                p_nodes = {n["node_id"]: n for n in r_persist_exec.json()["nodes"]}
                assert p_nodes["dedup"]["row_count"] == 3
                assert p_nodes["agg_record"]["rows"] == [{"quote_cnt": 3, "record_avg": pytest.approx(20.0)}]
                assert p_nodes["agg_eq"]["rows"] == [{"equal_weight_avg": pytest.approx(22.5)}]

                # --- 1C. 后端可复核 Excel & CSV 导出 + 重算复核一致 + 撤权后立即拒绝下载 ---
                exp_xlsx = client.post(
                    f"{ANALYSIS}/canvases/{c_persist_id}/exports",
                    headers=zhao_hdr,
                    json={"version": 1, "node_id": "agg_eq", "port": "output", "export_format": "xlsx"},
                )
                assert exp_xlsx.status_code == 200, exp_xlsx.text
                xlsx_id = str(exp_xlsx.json()["id"])
                dl_xlsx = client.get(f"{ANALYSIS}/exports/{xlsx_id}/download", headers=zhao_hdr)
                assert dl_xlsx.status_code == 200
                wb = openpyxl.load_workbook(io.BytesIO(dl_xlsx.content), data_only=False)
                assert wb.sheetnames == ["分析结果", "复核依据"]
                ws_rows = list(wb["分析结果"].iter_rows(values_only=True))
                assert ws_rows[2][0] == pytest.approx(22.5)

                exp_csv = client.post(
                    f"{ANALYSIS}/canvases/{c_persist_id}/exports",
                    headers=zhao_hdr,
                    json={"version": 1, "node_id": "agg_record", "port": "output", "export_format": "csv"},
                )
                assert exp_csv.status_code == 200, exp_csv.text
                csv_id = str(exp_csv.json()["id"])
                dl_csv = client.get(f"{ANALYSIS}/exports/{csv_id}/download", headers=zhao_hdr)
                assert dl_csv.status_code == 200
                parsed_csv = list(csv.reader(io.StringIO(dl_csv.content.decode("utf-8-sig"))))
                assert float(parsed_csv[1][parsed_csv[0].index("record_avg")]) == pytest.approx(20.0)

                verify_r = client.post(f"{ANALYSIS}/exports/{xlsx_id}/verify", headers=zhao_hdr)
                assert verify_r.status_code == 200, verify_r.text
                v_body = verify_r.json()
                assert v_body["verified"] is True
                assert v_body["status"] == "verified"
                assert v_body["hash_matched"] is True
                assert v_body["row_count_matched"] is True
                assert v_body["metrics_matched"] is True

                # 撤销赵磊导出权限 -> 下载立即被 403 拒绝
                pol_revoke = client.put(
                    f"{ANALYSIS}/datasets/{market_ds_id}/policies",
                    headers=admin_hdr,
                    json={
                        "version": ds_ver_pol,
                        "policies": [
                            {
                                "grantee_type": "employee",
                                "grantee_id": str(zhao_id),
                                "effect": "allow",
                                "row_scope_mode": "all_rows",
                                "allowed_operations": ["read", "run", "combine"],
                                "model_access_level": "summary",
                            }
                        ],
                    },
                )
                assert pol_revoke.status_code == 200, pol_revoke.text
                dl_denied = client.get(f"{ANALYSIS}/exports/{xlsx_id}/download", headers=zhao_hdr)
                assert dl_denied.status_code == 403, dl_denied.text

                # --- 1D. 扩展多区域数据：华东降价自主探索动态分支 + 实时 NDJSON 步骤流 + 人工暂停与撤销 ---
                reg_ds = client.post(
                    f"{ANALYSIS}/datasets/file",
                    headers=admin_hdr,
                    json={
                        "name": "华东价降多区域采价表",
                        "original_filename": "regional_east_drop.csv",
                        "batch_label": "首批",
                        "xlsx": _b64(_build_regional_price_csv(drop_region="华东")),
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": [
                            {"index": 1, "name": "region", "kind": "dimension"},
                            {"index": 2, "name": "period", "kind": "dimension"},
                            {"index": 3, "name": "store_id", "kind": "dimension"},
                            {"index": 4, "name": "price", "kind": "measure"},
                        ],
                    },
                )
                assert reg_ds.status_code == 200, reg_ds.text
                reg_ds_id = str(reg_ds.json()["id"])
                reg_pol = client.put(
                    f"{ANALYSIS}/datasets/{reg_ds_id}/policies",
                    headers=admin_hdr,
                    json={
                        "version": int(reg_ds.json()["version"]),
                        "policies": [
                            {
                                "grantee_type": "employee",
                                "grantee_id": str(zhao_id),
                                "effect": "allow",
                                "row_scope_mode": "all_rows",
                                "allowed_operations": ["read", "run", "combine"],
                                "model_access_level": "summary",
                            }
                        ],
                    },
                )
                assert reg_pol.status_code == 200, reg_pol.text

                c_reg = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=zhao_hdr,
                    json={
                        "name": "多区域采价探索画布",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "src",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": reg_ds_id},
                                }
                            ],
                            "edges": [],
                        },
                    },
                )
                assert c_reg.status_code == 200, c_reg.text
                c_reg_id = str(c_reg.json()["id"])

                task_r = client.post(
                    f"{ANALYSIS}/autonomous/tasks",
                    headers=zhao_hdr,
                    json={
                        "canvas_id": c_reg_id,
                        "goal": "按区域分析门店报价均价并对价格异常下降区域下钻",
                        "max_steps": 4,
                    },
                )
                assert task_r.status_code == 200, task_r.text
                task_id = str(task_r.json()["id"])

                # 通过 NDJSON 实时流连续执行 2 步（step 1 汇总 -> step 2 基于真实中间结果动态构建华东筛选分支）
                stream_r = client.post(
                    f"{ANALYSIS}/autonomous/tasks/{task_id}/stream",
                    headers={**zhao_hdr, "Accept": "application/x-ndjson"},
                    json={"max_steps_in_stream": 2},
                )
                assert stream_r.status_code == 200, stream_r.text
                frames = _parse_ndjson(stream_r.text)
                frame_types = [f["type"] for f in frames]
                assert "task_snapshot" in frame_types
                assert frame_types.count("step_completed") == 2
                assert frame_types[-1] == "done"

                task_after = client.get(f"{ANALYSIS}/autonomous/tasks/{task_id}", headers=zhao_hdr).json()
                wp_nodes = task_after["working_plan_json"]["nodes"]
                filter_nodes = [n for n in wp_nodes if n["type"] == "filter"]
                assert len(filter_nodes) == 1
                assert filter_nodes[0]["config"]["column"] == "region"
                assert filter_nodes[0]["config"].get("parameter") == "auto_param_s2"
                assert filter_nodes[0]["config"].get("value") is None
                step2 = task_after["steps"][-1]
                assert step2["action_kind"] == "add_filter"
                assert step2["nodes_executed"] is True
                bound_flt = step2["evidence_json"]["bound_filter"]
                assert bound_flt["column"] == "region"
                assert bound_flt["op"] == "eq"
                assert bound_flt["value"] == "华东"
                assert len(autonomous_captured_ctxs) == 2

                # 人工暂停与撤销最近一步，确认正式画布零改动
                pause_r = client.post(f"{ANALYSIS}/autonomous/tasks/{task_id}/pause", headers=zhao_hdr)
                assert pause_r.status_code == 200, pause_r.text
                assert pause_r.json()["status"] == "paused"

                undo_r = client.post(f"{ANALYSIS}/autonomous/tasks/{task_id}/undo", headers=zhao_hdr)
                assert undo_r.status_code == 200, undo_r.text
                assert not any(n["type"] == "filter" for n in undo_r.json()["working_plan_json"]["nodes"])

                canvas_unchanged = client.get(f"{ANALYSIS}/canvases/{c_reg_id}", headers=zhao_hdr).json()
                assert canvas_unchanged["version"] == 1
                assert len(canvas_unchanged["definition"]["nodes"]) == 1

                # --- 1E. 提问「门店覆盖率」触发缺失目标门店全集分母澄清（零模型调用） ---
                cov_cid = client.post(CHAT, headers=zhao_hdr, json={"canvas_id": c_reg_id}).json()["conversation_id"]
                reg_ds_ver = client.get(f"{ANALYSIS}/datasets/{reg_ds_id}/policies", headers=admin_hdr).json()[
                    "version"
                ]
                calls_before_cov = len(autonomous_captured_ctxs)
                cov_r = client.post(
                    f"{CHAT}/{cov_cid}/chat",
                    headers=zhao_hdr,
                    json={
                        "question": "帮我按区域统计门店覆盖率",
                        "proposal": {
                            "turn_id": str(uuid4()),
                            "workspace_id": str(uuid4()),
                            "revision": str(uuid4()),
                            "dataset_id": reg_ds_id,
                            "anchor": "src",
                            "anchor_port": "output",
                            "draft": {
                                "canvas_id": c_reg_id,
                                "version": 1,
                                "dataset_versions": {reg_ds_id: reg_ds_ver},
                                "definition": canvas_unchanged["definition"],
                                "parameters": [],
                            },
                        },
                    },
                )
                assert cov_r.status_code == 200, cov_r.text
                cov_events = _parse_sse_events(cov_r.text)
                clar_ev = next(
                    (e for e in cov_events if e.get("type") == "data-analysis-clarification"),
                    None,
                )
                assert clar_ev is not None, f"期望覆盖率缺分母澄清事件，实际：{cov_events}"
                assert clar_ev["data"]["reason_code"] == "missing_denominator"
                assert len(autonomous_captured_ctxs) == calls_before_cov
        finally:
            t_engine.dispose()
            asyncio.run(cleanup_golden_sample(sample))


def test_scenario_2_synthetic_field_promotion_e2e(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """场景二：地推采集多批追加与重复键提示、Q56 经办匹配边界反例、自然语言多轮筛选/标准化/汇总闭环。"""
    with temporary_platform_database(platform_admin_url) as (_, url):
        sample = asyncio.run(build_golden_sample(url))
        tenant = sample.tenants["A"]
        tenant_db_url = make_url(url).set(database=tenant.database_name).render_as_string(hide_password=False)
        settings = _build_settings(url, tmp_path)
        model_id = asyncio.run(_seed_ai_chat_route(url, enc_key=settings.config_encryption_key.get_secret_value()))

        # 构造带前导零工号 '001'（张敏，当前主部门 sales_1）及隐藏销售二部员工 '002'
        zhang_ming_emp = sample.accounts["张明"].employee_ids_by_tenant["A"]
        zhao_id = sample.accounts["赵磊"].employee_ids_by_tenant["A"]
        li_id = sample.accounts["李华"].employee_ids_by_tenant["A"]
        eng_a = create_engine(tenant_db_url, poolclass=NullPool)
        try:
            with eng_a.begin() as conn:
                conn.execute(
                    text(
                        "UPDATE employees SET employee_no = '001', display_name = '张敏', "
                        "primary_department_id = :dept WHERE id = :eid"
                    ),
                    {"dept": tenant.departments["sales_1"], "eid": zhang_ming_emp},
                )
                conn.execute(
                    text(
                        "INSERT INTO employees"
                        "(id, account_id, employee_type, employee_no, primary_department_id, display_name) "
                        "VALUES (:id2, :acc2, 'member', '002', :dept2, '二部隐藏地推')"
                    ),
                    {"id2": uuid4(), "acc2": uuid4(), "dept2": tenant.departments["sales_2"]},
                )
                admin_emp_id = conn.execute(
                    text("SELECT id FROM employees WHERE account_id = :aid"),
                    {"aid": tenant.initial_admin_account_id},
                ).scalar_one()
        finally:
            eng_a.dispose()

        # 权限分工：赵磊无组织读权；李华仅具 sales_1 部门范围内员工+部门读权 + AI 对话权
        _clear_employee_roles(tenant_db_url, [zhao_id, li_id])
        base_perms = [
            ANALYSIS_DATASET_READ,
            ANALYSIS_CANVAS_READ,
            ANALYSIS_CANVAS_MANAGE,
            ANALYSIS_CANVAS_EXECUTE,
            AI_ASSISTANT_USE,
        ]
        _grant_role(
            tenant_db_url,
            employee_id=zhao_id,
            department_id=tenant.departments["sales_1"],
            permission_codes=base_perms,
        )
        _grant_role(
            tenant_db_url,
            employee_id=li_id,
            department_id=tenant.departments["sales_1"],
            permission_codes=[*base_perms, USER_EMPLOYEE_READ, ORG_DEPARTMENT_READ],
            data_scope_type=TenantDataScopeType.DEPARTMENT,
        )

        # 模拟核准模型：验证外发载荷无原始常量/无真实列名，按批准代号生成筛选/汇总提案
        nl_payload_blobs: list[str] = []

        def _nl_respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            for msg in messages:
                for part in msg.parts:
                    content = getattr(part, "content", None)
                    if isinstance(content, str):
                        nl_payload_blobs.append(content)
            if info.function_tools:
                return ModelResponse(
                    parts=[ToolCallPart("analysis_propose", {"operations": _build_ops_from_nl_hints(messages)})],
                    usage=RequestUsage(input_tokens=220, output_tokens=90),
                )
            return ModelResponse(
                parts=[TextPart('{"intent":"nl_proposal"}')],
                usage=RequestUsage(input_tokens=80, output_tokens=20),
            )

        app = create_app(settings=settings)
        set_ai_override(
            app, get_ai_inner_model_builder, lambda _target, _timeout: (_make_streaming_model(_nl_respond), None)
        )

        try:
            with TestClient(app, base_url="https://testserver") as client:
                admin_hdr = _auth(
                    _login_tenant(
                        client,
                        username=tenant.initial_admin_username,
                        password=GOLDEN_ACCOUNT_PASSWORD,
                        tenant_id=tenant.tenant_id,
                    )
                )
                zhao_hdr = _auth(
                    _login_tenant(
                        client,
                        username=sample.accounts["赵磊"].username,
                        password=GOLDEN_ACCOUNT_PASSWORD,
                        tenant_id=tenant.tenant_id,
                    )
                )
                li_hdr = _auth(
                    _login_tenant(
                        client,
                        username=sample.accounts["李华"].username,
                        password=GOLDEN_ACCOUNT_PASSWORD,
                        tenant_id=tenant.tenant_id,
                    )
                )
                set_tenant_model_tier_grants(client, admin_hdr, {model_id: "summary"})

                # 在 sales_1 和 sales_2 下各建同名部门「地推组」，供同名部门阻断反例使用
                for parent_key in ("sales_1", "sales_2"):
                    r_d = client.post(
                        "/api/v1/tenant/org/departments",
                        headers=admin_hdr,
                        json={"parent_id": str(tenant.departments[parent_key]), "name": "地推组"},
                    )
                    assert r_d.status_code == 201, r_d.text

                # --- 2A. 多批次地推文件显式保存、批次追加、重复内容冲突（409）与 UniqueNode 重复键提示 ---
                promo_b1_csv = (
                    "visit_id,handler_emp_no,dept_name,region,channel,amount\n"
                    "V1,001,地推组,华东,ka,10\n"
                    "V2,001,财务部,华东,KA,20\n"
                )
                promo_b2_csv = "visit_id,handler_emp_no,dept_name,region,channel,amount\nV3,乙,财务部,华东,cvs,30\n"
                promo_dup_key_csv = (
                    "visit_id,handler_emp_no,dept_name,region,channel,amount\nV1,001,地推组,华东,ka,10\n"
                )

                ds_p = client.post(
                    f"{ANALYSIS}/datasets/file",
                    headers=admin_hdr,
                    json={
                        "name": "地推采集多批文件集",
                        "original_filename": "promo_b1.csv",
                        "batch_label": "第一批",
                        "xlsx": _b64(promo_b1_csv),
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": [
                            {"index": 1, "name": "visit_id", "kind": "dimension"},
                            {"index": 2, "name": "handler_emp_no", "kind": "dimension"},
                            {"index": 3, "name": "dept_name", "kind": "dimension"},
                            {"index": 4, "name": "region", "kind": "dimension"},
                            {"index": 5, "name": "channel", "kind": "dimension"},
                            {"index": 6, "name": "amount", "kind": "measure"},
                        ],
                    },
                )
                assert ds_p.status_code == 200, ds_p.text
                promo_ds_id = str(ds_p.json()["id"])

                # 重复同内容追加立即返回 409 duplicate_batch_content
                dup_batch = client.post(
                    f"{ANALYSIS}/datasets/{promo_ds_id}/batches",
                    headers=admin_hdr,
                    json={
                        "expected_version": int(ds_p.json()["version"]),
                        "original_filename": "promo_b1_again.csv",
                        "batch_label": "重复批",
                        "xlsx": _b64(promo_b1_csv),
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": [
                            {"index": 1, "name": "visit_id", "kind": "dimension"},
                            {"index": 2, "name": "handler_emp_no", "kind": "dimension"},
                            {"index": 3, "name": "dept_name", "kind": "dimension"},
                            {"index": 4, "name": "region", "kind": "dimension"},
                            {"index": 5, "name": "channel", "kind": "dimension"},
                            {"index": 6, "name": "amount", "kind": "measure"},
                        ],
                    },
                )
                assert dup_batch.status_code == 409, dup_batch.text
                assert dup_batch.json()["detail"]["conflict_kind"] == "duplicate_batch_content"

                # 追加第二批有效数据（3 条总计 amount = 10 + 20 + 30 = 60.0）
                ok_batch2 = client.post(
                    f"{ANALYSIS}/datasets/{promo_ds_id}/batches",
                    headers=admin_hdr,
                    json={
                        "expected_version": int(ds_p.json()["version"]),
                        "original_filename": "promo_b2.csv",
                        "batch_label": "第二批",
                        "xlsx": _b64(promo_b2_csv),
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": [
                            {"index": 1, "name": "visit_id", "kind": "dimension"},
                            {"index": 2, "name": "handler_emp_no", "kind": "dimension"},
                            {"index": 3, "name": "dept_name", "kind": "dimension"},
                            {"index": 4, "name": "region", "kind": "dimension"},
                            {"index": 5, "name": "channel", "kind": "dimension"},
                            {"index": 6, "name": "amount", "kind": "measure"},
                        ],
                    },
                )
                assert ok_batch2.status_code == 200, ok_batch2.text

                # 另建一个含重复 visit_id 的地推集验证 UniqueNode 重复键冲突阻断
                ds_dup = client.post(
                    f"{ANALYSIS}/datasets/file",
                    headers=admin_hdr,
                    json={
                        "name": "地推重复键校验集",
                        "original_filename": "promo_b1.csv",
                        "batch_label": "批1",
                        "xlsx": _b64(promo_b1_csv),
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": [
                            {"index": 1, "name": "visit_id", "kind": "dimension"},
                            {"index": 2, "name": "handler_emp_no", "kind": "dimension"},
                            {"index": 3, "name": "dept_name", "kind": "dimension"},
                            {"index": 4, "name": "region", "kind": "dimension"},
                            {"index": 5, "name": "channel", "kind": "dimension"},
                            {"index": 6, "name": "amount", "kind": "measure"},
                        ],
                    },
                )
                assert ds_dup.status_code == 200, ds_dup.text
                ds_dup_id = str(ds_dup.json()["id"])
                app_dup_key = client.post(
                    f"{ANALYSIS}/datasets/{ds_dup_id}/batches",
                    headers=admin_hdr,
                    json={
                        "expected_version": int(ds_dup.json()["version"]),
                        "original_filename": "promo_dup_key.csv",
                        "batch_label": "批2含重键",
                        "xlsx": _b64(promo_dup_key_csv),
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": [
                            {"index": 1, "name": "visit_id", "kind": "dimension"},
                            {"index": 2, "name": "handler_emp_no", "kind": "dimension"},
                            {"index": 3, "name": "dept_name", "kind": "dimension"},
                            {"index": 4, "name": "region", "kind": "dimension"},
                            {"index": 5, "name": "channel", "kind": "dimension"},
                            {"index": 6, "name": "amount", "kind": "measure"},
                        ],
                    },
                )
                assert app_dup_key.status_code == 200, app_dup_key.text

                c_uniq = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=admin_hdr,
                    json={
                        "name": "地推唯一键校验画布",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "src",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": ds_dup_id},
                                },
                                {
                                    "id": "u_chk",
                                    "type": "validate_unique",
                                    "config_version": 1,
                                    "config": {"keys": ["visit_id"]},
                                },
                            ],
                            "edges": [_edge("src", "u_chk")],
                        },
                    },
                )
                assert c_uniq.status_code == 200, c_uniq.text
                r_uniq_err = client.post(
                    f"{ANALYSIS}/canvases/{c_uniq.json()['id']}/execute",
                    headers=admin_hdr,
                    json={"version": 1, "run_id": str(uuid4())},
                )
                assert r_uniq_err.status_code == 422, r_uniq_err.text
                assert "duplicate_key" in r_uniq_err.text or "重复" in r_uniq_err.text

                # 授权赵磊和李华访问地推主集
                pol_promo = client.put(
                    f"{ANALYSIS}/datasets/{promo_ds_id}/policies",
                    headers=admin_hdr,
                    json={
                        "version": int(ok_batch2.json()["version"]),
                        "policies": [
                            {
                                "grantee_type": "employee",
                                "grantee_id": str(eid),
                                "effect": "allow",
                                "row_scope_mode": "all_rows",
                                "allowed_operations": ["read", "run", "combine"],
                                "model_access_level": "summary",
                            }
                            for eid in (admin_emp_id, zhao_id, li_id)
                        ],
                    },
                )
                assert pol_promo.status_code == 200, pol_promo.text

                # --- 2B. Q56 经办匹配全量边界与反例 ---
                def _org_plan(cfg: dict[str, object]) -> dict[str, object]:
                    return {
                        "schema_version": 2,
                        "nodes": [
                            {
                                "id": "src",
                                "type": "dataset",
                                "config_version": 1,
                                "config": {"dataset_id": promo_ds_id},
                            },
                            {"id": "m", "type": "org_match", "config_version": 1, "config": cfg},
                            {
                                "id": "agg",
                                "type": "aggregate",
                                "config_version": 1,
                                "config": {
                                    "groups": [],
                                    "measures": [
                                        {"op": "count", "column": None, "alias": "cnt"},
                                        {"op": "sum", "column": "amount", "alias": "total_amount"},
                                    ],
                                },
                            },
                        ],
                        "edges": [_edge("src", "m"), _edge("m", "agg")],
                    }

                # 反例 1：无组织读权（赵磊）拒绝隐式查库（403）
                r_no_org = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=zhao_hdr,
                    json={
                        "name": "无组织权经办匹配",
                        "definition": _org_plan(
                            {"mode": "employee_no", "left_key": "handler_emp_no", "include_primary_department": True}
                        ),
                    },
                )
                assert r_no_org.status_code == 403, r_no_org.text

                # 正常匹配（李华）：保留前导零 '001'、金额合计 = 60.0、未匹配行「乙」保留不丢弃、标注当前主部门
                c_match = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=li_hdr,
                    json={
                        "name": "地推经办匹配画布",
                        "definition": _org_plan(
                            {"mode": "employee_no", "left_key": "handler_emp_no", "include_primary_department": True}
                        ),
                    },
                )
                assert c_match.status_code == 200, c_match.text
                c_match_id = str(c_match.json()["id"])

                r_match_1 = client.post(
                    f"{ANALYSIS}/canvases/{c_match_id}/execute",
                    headers=li_hdr,
                    json={"version": 1, "run_id": str(uuid4()), "use_cache": True},
                )
                assert r_match_1.status_code == 200, r_match_1.text
                m_nodes_1 = {n["node_id"]: n["rows"] for n in r_match_1.json()["nodes"]}
                assert m_nodes_1["agg"] == [{"cnt": 3, "total_amount": pytest.approx(60.0)}]
                by_v1 = {r["visit_id"]: r for r in m_nodes_1["m"]}
                assert by_v1["V1"]["matched_employee_no"] == "001"
                assert by_v1["V1"]["matched_employee_name"] == "张敏"
                assert by_v1["V1"]["matched_current_primary_department"] == "销售一部"
                assert by_v1["V3"]["handler_emp_no"] == "乙"
                assert by_v1["V3"]["matched_employee_no"] is None
                assert by_v1["V3"]["matched_current_primary_department"] is None
                # 绝不泄露隐藏的销售二部员工 '002'
                assert "二部隐藏地推" not in r_match_1.text

                # 调岗后：将 001 主部门迁至财务部，李华仅见 sales_1 不会扩权，管理员可见最新当前主部门
                eng_t = create_engine(tenant_db_url, poolclass=NullPool)
                try:
                    with eng_t.begin() as conn:
                        conn.execute(
                            text("UPDATE employees SET primary_department_id = :d WHERE id = :eid"),
                            {"d": tenant.departments["finance"], "eid": zhang_ming_emp},
                        )
                finally:
                    eng_t.dispose()

                # 李华权限范围仍仅限 sales_1：调岗到财务部后，即使开启节点缓存，org_lookup 摘要变化也会自动失效旧缓存
                r_after_transfer_li = client.post(
                    f"{ANALYSIS}/canvases/{c_match_id}/execute",
                    headers=li_hdr,
                    json={"version": 1, "run_id": str(uuid4()), "use_cache": True},
                )
                assert r_after_transfer_li.status_code == 200, r_after_transfer_li.text
                by_v_li_post = {
                    r["visit_id"]: r
                    for r in {n["node_id"]: n["rows"] for n in r_after_transfer_li.json()["nodes"]}["m"]
                }
                assert by_v_li_post["V1"]["matched_current_primary_department"] is None
                assert by_v_li_post["V1"]["matched_employee_no"] is None
                assert all(r["matched_current_primary_department"] is None for r in by_v_li_post.values())

                # 管理员（全域可见）执行同口径画布：展示最新「当前主部门」= 财务部（字段名显式标明）
                c_match_adm = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=admin_hdr,
                    json={
                        "name": "调岗当前主部门校验画布",
                        "definition": _org_plan(
                            {"mode": "employee_no", "left_key": "handler_emp_no", "include_primary_department": True}
                        ),
                    },
                )
                assert c_match_adm.status_code == 200, c_match_adm.text
                r_after_transfer_adm = client.post(
                    f"{ANALYSIS}/canvases/{c_match_adm.json()['id']}/execute",
                    headers=admin_hdr,
                    json={"version": 1, "run_id": str(uuid4()), "use_cache": False},
                )
                assert r_after_transfer_adm.status_code == 200, r_after_transfer_adm.text
                by_v_adm = {
                    r["visit_id"]: r
                    for r in {n["node_id"]: n["rows"] for n in r_after_transfer_adm.json()["nodes"]}["m"]
                }
                assert by_v_adm["V1"]["matched_current_primary_department"] == "财务部"

                # 反例 2：同名部门「地推组」（分属 sales_1 与 sales_2）reject 硬阻断防倍增
                c_ambig = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=admin_hdr,
                    json={
                        "name": "同名部门阻断画布",
                        "definition": _org_plan(
                            {
                                "mode": "department",
                                "left_key": "dept_name",
                                "department_match_by": "name",
                                "on_conflict": "reject",
                            }
                        ),
                    },
                )
                assert c_ambig.status_code == 200, c_ambig.text
                r_ambig = client.post(
                    f"{ANALYSIS}/canvases/{c_ambig.json()['id']}/execute",
                    headers=admin_hdr,
                    json={"version": 1, "run_id": str(uuid4())},
                )
                assert r_ambig.status_code == 422, r_ambig.text
                assert "org_match_ambiguous_department" in r_ambig.text

                # 反例 3：关联右表重复键阻断防倍增
                c_join_dup = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=admin_hdr,
                    json={
                        "name": "重复右键阻断画布",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "src",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": promo_ds_id},
                                },
                                {
                                    "id": "dim",
                                    "type": "excel",
                                    "config_version": 1,
                                    "config": {"columns": {"visit_id": "dimension", "tag": "dimension"}},
                                },
                                {
                                    "id": "j",
                                    "type": "join",
                                    "config_version": 1,
                                    "config": {"left_key": "visit_id", "right_key": "visit_id", "how": "left"},
                                },
                            ],
                            "edges": [
                                _edge("src", "j", target_port="left"),
                                _edge("dim", "j", target_port="right"),
                            ],
                        },
                    },
                )
                assert c_join_dup.status_code == 200, c_join_dup.text
                run_dup_j = str(uuid4())
                tkt_dup_j = client.post(
                    f"{ANALYSIS}/excel/inspect",
                    headers=admin_hdr,
                    json={
                        "run_id": run_dup_j,
                        "node_id": "dim",
                        "xlsx": _b64("visit_id,tag\nV1,重点\nV1,重复重点\n"),
                        "sheet": "CSV",
                        "header": 1,
                        "selected_columns": [
                            {"index": 1, "name": "visit_id", "kind": "dimension"},
                            {"index": 2, "name": "tag", "kind": "dimension"},
                        ],
                    },
                ).json()["ticket"]
                r_dup_j = client.post(
                    f"{ANALYSIS}/canvases/{c_join_dup.json()['id']}/execute",
                    headers=admin_hdr,
                    json={"version": 1, "run_id": run_dup_j, "excel_inputs": {"dim": tkt_dup_j}},
                )
                assert r_dup_j.status_code == 422, r_dup_j.text
                assert "duplicate_right_key" in r_dup_j.text

                # --- 2C. 标准化规则集 + 自然语言带条件提问与多轮追问完成筛选/标准化/汇总闭环 ---
                rs_r = client.post(
                    f"{ANALYSIS}/rules",
                    headers=admin_hdr,
                    json={
                        "name": "渠道名称标准化规则",
                        "rule_kind": "value_mapping",
                        "description": "将小写 ka/cvs 统一规范为 KA/CVS",
                        "rules": [
                            {"rule_id": "r_ka", "source": "ka", "target": "KA"},
                            {"rule_id": "r_cvs", "source": "cvs", "target": "CVS"},
                        ],
                    },
                )
                assert rs_r.status_code == 200, rs_r.text
                rule_set_id = str(rs_r.json()["id"])

                c_std = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=li_hdr,
                    json={
                        "name": "地推标准化分析画布",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "src",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": promo_ds_id},
                                },
                                {
                                    "id": "std_ch",
                                    "type": "standardize",
                                    "config_version": 1,
                                    "config": {
                                        "column": "channel",
                                        "rule_set_id": rule_set_id,
                                        "rule_version": 1,
                                        "rules": [{"kind": "exact_map", "mapping": {"ka": "KA", "cvs": "CVS"}}],
                                    },
                                },
                                {
                                    "id": "agg_ch",
                                    "type": "aggregate",
                                    "config_version": 1,
                                    "config": {
                                        "groups": ["channel"],
                                        "measures": [{"op": "sum", "column": "amount", "alias": "total_amount"}],
                                    },
                                },
                            ],
                            "edges": [_edge("src", "std_ch"), _edge("std_ch", "agg_ch")],
                        },
                    },
                )
                assert c_std.status_code == 200, c_std.text
                c_std_id = str(c_std.json()["id"])
                r_std = client.post(
                    f"{ANALYSIS}/canvases/{c_std_id}/execute",
                    headers=li_hdr,
                    json={"version": 1, "run_id": str(uuid4())},
                )
                assert r_std.status_code == 200, r_std.text
                std_agg = {
                    r["channel"]: r["total_amount"]
                    for r in {n["node_id"]: n["rows"] for n in r_std.json()["nodes"]}["agg_ch"]
                }
                assert std_agg == {"KA": pytest.approx(30.0), "CVS": pytest.approx(30.0)}

                # 自然语言第 1 轮带条件提问 -> 生成提案
                base_draft_def = {
                    "schema_version": 2,
                    "nodes": [
                        {"id": "src", "type": "dataset", "config_version": 1, "config": {"dataset_id": promo_ds_id}}
                    ],
                    "edges": [],
                }
                c_nl = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=li_hdr,
                    json={"name": "地推自然语言多轮画布", "definition": base_draft_def},
                )
                assert c_nl.status_code == 200, c_nl.text
                c_nl_id = str(c_nl.json()["id"])
                promo_ds_ver = client.get(f"{ANALYSIS}/datasets/{promo_ds_id}/policies", headers=admin_hdr).json()[
                    "version"
                ]
                t1_conv_id = str(
                    client.post(CHAT, headers=li_hdr, json={"canvas_id": c_nl_id}).json()["conversation_id"]
                )

                def _make_nl_base() -> dict[str, Any]:
                    return {
                        "turn_id": str(uuid4()),
                        "workspace_id": str(uuid4()),
                        "revision": str(uuid4()),
                        "dataset_id": promo_ds_id,
                        "anchor": "src",
                        "anchor_port": "output",
                        "draft": {
                            "canvas_id": c_nl_id,
                            "version": 1,
                            "dataset_versions": {promo_ds_id: promo_ds_ver},
                            "definition": base_draft_def,
                            "parameters": [],
                        },
                    }

                b_t1 = _make_nl_base()
                turn1 = client.post(
                    f"{CHAT}/{t1_conv_id}/chat",
                    headers=li_hdr,
                    json={"question": "只看华东按 channel 统计 amount 总和", "proposal": b_t1},
                )
                assert turn1.status_code == 200, turn1.text
                t1_events = _parse_sse_events(turn1.text)
                assert any(e.get("type") == "data-analysis-proposal" for e in t1_events), t1_events
                rev_t1 = client.post(
                    f"{ANALYSIS}/proposals/{t1_conv_id}",
                    headers=li_hdr,
                    json={"action": "inspect", "base": b_t1},
                ).json()
                assert rev_t1["state"] == "ready"
                assert any(n["type"] == "filter" for n in rev_t1["candidate"]["nodes"])

                # 自然语言第 2 轮多轮追问（增量追加筛选条件）-> 承接上下文并生成提案/或前置确认后实算
                b_t2 = _make_nl_base()
                turn2 = client.post(
                    f"{CHAT}/{t1_conv_id}/chat",
                    headers=li_hdr,
                    json={"question": "再筛选 amount 大于 15", "proposal": b_t2},
                )
                assert turn2.status_code == 200, turn2.text
                t2_events = _parse_sse_events(turn2.text)
                t2_outline = next(
                    (e["data"] for e in t2_events if e.get("type") == "data-analysis-plan-outline"),
                    None,
                )
                b_t2_final: dict[str, Any] = b_t2
                if t2_outline is not None:
                    b_t2_final = {**b_t2, "turn_id": str(uuid4())}
                    turn2_confirm = client.post(
                        f"{CHAT}/{t1_conv_id}/chat",
                        headers=li_hdr,
                        json={
                            "question": "确认执行上述分析方案",
                            "proposal": b_t2_final,
                            "confirmed_plan_id": t2_outline["plan_id"],
                        },
                    )
                    assert turn2_confirm.status_code == 200, turn2_confirm.text
                    assert any(e.get("type") == "data-analysis-proposal" for e in _parse_sse_events(turn2_confirm.text))
                else:
                    assert any(e.get("type") == "data-analysis-proposal" for e in t2_events), t2_events
                rev_t2 = client.post(
                    f"{ANALYSIS}/proposals/{t1_conv_id}",
                    headers=li_hdr,
                    json={"action": "inspect", "base": b_t2_final},
                ).json()
                assert rev_t2["state"] == "ready"
                t2_cand = rev_t2["candidate"]
                filter_nodes = [n for n in t2_cand["nodes"] if n["type"] == "filter"]
                assert len(filter_nodes) == 2
                # 对第 2 轮候选图真实预览：V1(10)被剔除，仅保留 V2(KA,20) 与 V3(cvs,30)
                agg_node_id = next(n["id"] for n in t2_cand["nodes"] if n["type"] == "aggregate")
                t2_draft: dict[str, Any] = b_t2_final["draft"]
                prev_t2 = client.post(
                    f"{ANALYSIS}/draft/preview",
                    headers=li_hdr,
                    json={**t2_draft, "definition": t2_cand, "node_id": agg_node_id, "port": "output"},
                )
                assert prev_t2.status_code == 200, prev_t2.text
                prev_rows = prev_t2.json()["nodes"][-1]["rows"]
                assert {r["channel"]: pytest.approx(float(r["total"])) for r in prev_rows} == {
                    "KA": 20.0,
                    "cvs": 30.0,
                }

                # 验证实发网关报文零明文筛选值与零真实列名泄露
                all_egress = "\n".join(nl_payload_blobs)
                for raw_tok in ("华东", "amount", "channel", "visit_id", "handler_emp_no"):
                    assert raw_tok not in all_egress, f"外发报文不得包含明文「{raw_tok}」"
        finally:
            asyncio.run(cleanup_golden_sample(sample))


def test_scenario_3_synthetic_channel_sales_e2e(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """场景三 · 合成渠道销售全链路：五级授权、复杂方案先确认、四档按需调用、主备立停与全链路审计证据。"""
    ext_db_name = f"ext_q401_sales_{uuid4().hex[:8]}"
    with (
        temporary_platform_database(platform_admin_url) as (_, url),
        _temporary_external_pg_db(
            platform_admin_url,
            db_name=ext_db_name,
            init_sql=[
                (
                    "CREATE TABLE channel_sales ("
                    "dealer_code TEXT NOT NULL, "
                    "region TEXT NOT NULL, "
                    "dealer_phone TEXT NOT NULL, "
                    "secret_margin NUMERIC(10, 2) NOT NULL, "
                    "sales_amount NUMERIC(12, 2) NOT NULL)"
                ),
                (
                    "INSERT INTO channel_sales VALUES "
                    "('DL01', '华东', '13800138001', 91.50, 200.00), "
                    "('DL02', '华东', '13800138002', 88.20, 400.00), "
                    "('DL03', '华南', '13900139003', 77.77, 9000.00)"
                ),
                ("CREATE TABLE channel_targets (dealer_code TEXT NOT NULL, target_amount NUMERIC(12, 2) NOT NULL)"),
                ("INSERT INTO channel_targets VALUES ('DL01', 250.00), ('DL02', 500.00), ('DL03', 10000.00)"),
            ],
        ) as (biz_host, biz_port, biz_db, biz_user, biz_pass),
    ):
        sample = asyncio.run(build_golden_sample(url))
        tenant = sample.tenants["A"]
        tenant_db_url = make_url(url).set(database=tenant.database_name).render_as_string(hide_password=False)
        settings = _build_settings(url, tmp_path)
        primary_id, backup_id = asyncio.run(
            _seed_primary_backup_v5_route(url, enc_key=settings.config_encryption_key.get_secret_value())
        )

        # 受限分析师赵磊 + 合规审核员陈静
        zhao_id = sample.accounts["赵磊"].employee_ids_by_tenant["A"]
        chen_id = sample.accounts["陈静"].employee_ids_by_tenant["A"]
        _clear_employee_roles(tenant_db_url, [zhao_id, chen_id])
        _grant_role(
            tenant_db_url,
            employee_id=zhao_id,
            department_id=tenant.departments["sales_1"],
            permission_codes=[
                ANALYSIS_DATASET_READ,
                ANALYSIS_CANVAS_READ,
                ANALYSIS_CANVAS_MANAGE,
                ANALYSIS_CANVAS_EXECUTE,
                AI_ASSISTANT_USE,
            ],
        )
        _grant_role(
            tenant_db_url,
            employee_id=chen_id,
            department_id=tenant.departments["sales_1"],
            permission_codes=[
                ANALYSIS_DATASET_READ,
                ANALYSIS_CANVAS_READ,
                AUDIT_LOG_READ,
            ],
        )

        # 可控主备模拟模型：记录每次实发给网关的目标模型和载荷
        invoked_targets: list[tuple[str, str]] = []
        captured_payloads: list[str] = []
        fail_primary_429 = False
        on_primary_429_hook: list[Any] = []

        def _inner_builder(target: ResolvedModelTarget, _timeout: float) -> tuple[Model, None]:
            def _respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
                invoked_targets.append((target.model_name, target.provider_code.value))
                for msg in messages:
                    for part in msg.parts:
                        c = getattr(part, "content", None)
                        if isinstance(c, str):
                            captured_payloads.append(c)
                if fail_primary_429 and target.provider_code is AiProviderCode.DEEPSEEK:
                    for fn in on_primary_429_hook:
                        fn()
                    raise ModelHTTPError(status_code=429, model_name=target.model_name, body={"error": "rate_limit"})

                if info.function_tools:
                    tool_names = {t.name for t in info.function_tools}
                    if "analysis_propose" in tool_names:
                        return ModelResponse(
                            parts=[
                                ToolCallPart("analysis_propose", {"operations": _build_ops_from_nl_hints(messages)})
                            ],
                            usage=RequestUsage(input_tokens=260, output_tokens=110),
                        )
                    return ModelResponse(
                        parts=[ToolCallPart(info.function_tools[0].name, {})],
                        usage=RequestUsage(input_tokens=150, output_tokens=40),
                    )
                # 工具返回后按协议返回 intent JSON
                intent_val = "facts"
                for msg in messages:
                    for part in getattr(msg, "parts", ()):
                        content = getattr(part, "content", None)
                        if isinstance(content, str) and '"source":"intent"' in content:
                            parsed = json.loads(content)
                            if isinstance(parsed, list) and parsed and isinstance(parsed[0], dict):
                                intent_val = str(parsed[0].get("intent") or "facts")
                return ModelResponse(
                    parts=[TextPart(json.dumps({"intent": intent_val}))],
                    usage=RequestUsage(input_tokens=120, output_tokens=30),
                )

            return _make_streaming_model(_respond), None

        app = create_app(settings=settings)
        set_ai_override(app, get_ai_inner_model_builder, _inner_builder)

        plat_engine = create_engine(url, poolclass=NullPool)
        try:
            with TestClient(app, base_url="https://testserver") as client:
                admin_hdr = _auth(
                    _login_tenant(
                        client,
                        username=tenant.initial_admin_username,
                        password=GOLDEN_ACCOUNT_PASSWORD,
                        tenant_id=tenant.tenant_id,
                    )
                )
                zhao_hdr = _auth(
                    _login_tenant(
                        client,
                        username=sample.accounts["赵磊"].username,
                        password=GOLDEN_ACCOUNT_PASSWORD,
                        tenant_id=tenant.tenant_id,
                    )
                )
                chen_hdr = _auth(
                    _login_tenant(
                        client,
                        username=sample.accounts["陈静"].username,
                        password=GOLDEN_ACCOUNT_PASSWORD,
                        tenant_id=tenant.tenant_id,
                    )
                )

                # 开启租户 summary + sample 档位并授予主备模型最高 sample 档
                _set_tenant_setting(client, admin_hdr, ANALYSIS_MODEL_ACCESS_LEVELS_KEY, "schema,summary,sample")
                set_tenant_model_tier_grants(client, admin_hdr, {primary_id: "sample", backup_id: "sample"})

                # --- 3A. 无部门外部只读 PG 渠道销售表 + 目标表 + 五级策略 ---
                ds_src = client.post(
                    "/api/v1/tenant/data-sources",
                    headers=admin_hdr,
                    json={
                        "code": "q401_channel_pg",
                        "name": "渠道销售外部只读库",
                        "db_kind": "postgresql",
                        "host": biz_host,
                        "port": biz_port,
                        "database_name": biz_db,
                        "schema_name": "public",
                        "username": biz_user,
                        "password": biz_pass,
                        "ssl_mode": "disable",
                        "allowed_tables": ["channel_sales", "channel_targets"],
                    },
                )
                assert ds_src.status_code == 201, ds_src.text
                source_id = str(ds_src.json()["id"])

                ds_sales = client.post(
                    f"{ANALYSIS}/datasets",
                    headers=admin_hdr,
                    json={
                        "name": "渠道销售明细表",
                        "definition": {
                            "kind": "external",
                            "external": {
                                "source_id": source_id,
                                "table": "channel_sales",
                                "person_related": False,
                                "columns": {
                                    "dealer_code": "dimension",
                                    "region": "dimension",
                                    "dealer_phone": "dimension",
                                    "secret_margin": "measure",
                                    "sales_amount": "measure",
                                },
                            },
                        },
                    },
                )
                assert ds_sales.status_code == 200, ds_sales.text
                sales_ds_id = str(ds_sales.json()["id"])

                ds_targets = client.post(
                    f"{ANALYSIS}/datasets",
                    headers=admin_hdr,
                    json={
                        "name": "渠道销售目标表",
                        "definition": {
                            "kind": "external",
                            "external": {
                                "source_id": source_id,
                                "table": "channel_targets",
                                "person_related": False,
                                "columns": {
                                    "dealer_code": "dimension",
                                    "target_amount": "measure",
                                },
                            },
                        },
                    },
                )
                assert ds_targets.status_code == 200, ds_targets.text
                targets_ds_id = str(ds_targets.json()["id"])

                # 五级授权：赵磊仅见华东 + 隐藏 secret_margin + 脱敏 dealer_phone + 允许 sample 档；陈静审核员只读
                pv_sales = client.get(f"{ANALYSIS}/datasets/{sales_ds_id}/policies", headers=admin_hdr).json()[
                    "version"
                ]
                pol_sales = client.put(
                    f"{ANALYSIS}/datasets/{sales_ds_id}/policies",
                    headers=admin_hdr,
                    json={
                        "version": pv_sales,
                        "policies": [
                            {
                                "grantee_type": "employee",
                                "grantee_id": str(zhao_id),
                                "effect": "allow",
                                "row_scope_mode": "business_key",
                                "row_scope_config": {"filters": [{"column": "region", "values": ["华东"]}]},
                                "field_policies": {"secret_margin": "hide", "dealer_phone": "mask"},
                                "allowed_operations": ["read", "run", "combine"],
                                "model_access_level": "sample",
                            },
                            {
                                "grantee_type": "employee",
                                "grantee_id": str(chen_id),
                                "effect": "allow",
                                "row_scope_mode": "business_key",
                                "row_scope_config": {"filters": [{"column": "region", "values": ["华东"]}]},
                                "field_policies": {"secret_margin": "hide", "dealer_phone": "mask"},
                                "allowed_operations": ["read"],
                                "model_access_level": "schema",
                            },
                        ],
                    },
                )
                assert pol_sales.status_code == 200, pol_sales.text

                pv_targets = client.get(f"{ANALYSIS}/datasets/{targets_ds_id}/policies", headers=admin_hdr).json()[
                    "version"
                ]
                pol_targets = client.put(
                    f"{ANALYSIS}/datasets/{targets_ds_id}/policies",
                    headers=admin_hdr,
                    json={
                        "version": pv_targets,
                        "policies": [
                            {
                                "grantee_type": "employee",
                                "grantee_id": str(zhao_id),
                                "effect": "allow",
                                "row_scope_mode": "all_rows",
                                "allowed_operations": ["read", "run", "combine"],
                                "model_access_level": "summary",
                            },
                            {
                                "grantee_type": "employee",
                                "grantee_id": str(chen_id),
                                "effect": "allow",
                                "row_scope_mode": "all_rows",
                                "allowed_operations": ["read"],
                                "model_access_level": "schema",
                            },
                        ],
                    },
                )
                assert pol_targets.status_code == 200, pol_targets.text

                # 建立双表正式画布（带区域汇总节点）并由赵磊执行：验证零华南贡献、零 secret_margin、脱敏手机号
                canvas_def = {
                    "schema_version": 2,
                    "nodes": [
                        {"id": "src_s", "type": "dataset", "config_version": 1, "config": {"dataset_id": sales_ds_id}},
                        {
                            "id": "src_t",
                            "type": "dataset",
                            "config_version": 1,
                            "config": {"dataset_id": targets_ds_id},
                        },
                        {
                            "id": "agg_east",
                            "type": "aggregate",
                            "config_version": 1,
                            "config": {
                                "groups": ["region"],
                                "measures": [
                                    {"op": "count", "column": None, "alias": "dealer_cnt"},
                                    {"op": "sum", "column": "sales_amount", "alias": "total_sales"},
                                ],
                            },
                        },
                    ],
                    "edges": [_edge("src_s", "agg_east")],
                }
                c_sales = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=zhao_hdr,
                    json={"name": "渠道销售华东分析画布", "definition": canvas_def},
                )
                assert c_sales.status_code == 200, c_sales.text
                c_sales_id = str(c_sales.json()["id"])

                r_exec = client.post(
                    f"{ANALYSIS}/canvases/{c_sales_id}/execute",
                    headers=zhao_hdr,
                    json={"version": 1, "run_id": str(uuid4())},
                )
                assert r_exec.status_code == 200, r_exec.text
                exec_json = r_exec.json()
                exec_nodes = {n["node_id"]: n for n in exec_json["nodes"]}
                assert "secret_margin" not in exec_nodes["src_s"]["columns"]
                assert exec_nodes["agg_east"]["rows"] == [
                    {"region": "华东", "dealer_cnt": 2, "total_sales": pytest.approx(600.0)}
                ]
                assert "华南" not in r_exec.text
                assert "9000" not in r_exec.text
                assert "13800138001" not in r_exec.text
                assert "91.5" not in r_exec.text
                agg_evidence = exec_nodes["agg_east"]["evidence"]
                src_evidence = exec_nodes["src_s"]["evidence"]
                assert agg_evidence
                assert src_evidence

                # 建立分析会话
                conv_id = str(
                    client.post(CHAT, headers=zhao_hdr, json={"canvas_id": c_sales_id}).json()["conversation_id"]
                )
                chat_url = f"{CHAT}/{conv_id}/chat"
                prop_url = f"{ANALYSIS}/proposals/{conv_id}"
                sales_ver = client.get(f"{ANALYSIS}/datasets/{sales_ds_id}/policies", headers=admin_hdr).json()[
                    "version"
                ]
                targets_ver = client.get(f"{ANALYSIS}/datasets/{targets_ds_id}/policies", headers=admin_hdr).json()[
                    "version"
                ]

                def _make_sales_base(canvas_ver: int = 1) -> dict[str, Any]:
                    return {
                        "turn_id": str(uuid4()),
                        "workspace_id": str(uuid4()),
                        "revision": str(uuid4()),
                        "dataset_id": sales_ds_id,
                        "anchor": "src_s",
                        "anchor_port": "output",
                        "draft": {
                            "canvas_id": c_sales_id,
                            "version": canvas_ver,
                            "dataset_versions": {sales_ds_id: sales_ver, targets_ds_id: targets_ver},
                            "definition": canvas_def,
                            "parameters": [],
                        },
                    }

                # --- 3B. 复杂跨源关联对比先出待确认方案大纲（零模型调用），确认后生成差异提案 ---
                calls_before_outline = len(invoked_targets)
                b_complex = _make_sales_base()
                r_complex = client.post(
                    chat_url,
                    headers=zhao_hdr,
                    json={
                        "question": (
                            "把渠道销售明细表和渠道销售目标表按 dealer_code 关联，再按 region 汇总 sales_amount 总和"
                        ),
                        "proposal": b_complex,
                    },
                )
                assert r_complex.status_code == 200, r_complex.text
                complex_events = _parse_sse_events(r_complex.text)
                outline_data = next(
                    (e["data"] for e in complex_events if e.get("type") == "data-analysis-plan-outline"),
                    None,
                )
                assert outline_data is not None, f"复杂跨源关联必须先返回待确认大纲，实际：{complex_events}"
                assert len(invoked_targets) == calls_before_outline, "出方案大纲前必须零模型调用"

                # 人类确认大纲 -> 调用模型生成差异提案
                b_confirm = {**b_complex, "turn_id": str(uuid4())}
                r_confirm = client.post(
                    chat_url,
                    headers=zhao_hdr,
                    json={
                        "question": "确认执行上述分析方案",
                        "proposal": b_confirm,
                        "confirmed_plan_id": outline_data["plan_id"],
                    },
                )
                assert r_confirm.status_code == 200, r_confirm.text
                confirm_events = _parse_sse_events(r_confirm.text)
                prop_data = next(e["data"] for e in confirm_events if e.get("type") == "data-analysis-proposal")
                proposal_id = str(prop_data["proposal_id"])
                rev_join = client.post(
                    prop_url,
                    headers=zhao_hdr,
                    json={"action": "inspect", "base": b_confirm},
                ).json()
                assert rev_join["state"] == "ready"
                assert any(n["type"] == "join" for n in rev_join["candidate"]["nodes"])

                # --- 3C. 四档按需调用（summary 汇总问答绑定计算证据 + sample 抽样严格脱敏） ---
                r_facts = client.post(
                    chat_url,
                    headers=zhao_hdr,
                    json={"question": "请解读当前华东渠道销售额汇总结果", "evidence": agg_evidence},
                )
                assert r_facts.status_code == 200, r_facts.text
                facts_ans = next(
                    e["data"] for e in _parse_sse_events(r_facts.text) if e.get("type") == "data-analysis-answer"
                )
                assert facts_ans["effective_model_access_level"] == "summary"
                calc_ev = facts_ans["calculation_evidence"]
                assert calc_ev is not None
                assert calc_ev["node_id"] == "agg_east"
                assert calc_ev["canvas_version"] == 1
                assert any(s["source_id"] == f"dataset:{sales_ds_id}" for s in calc_ev["source_versions"])
                assert len(facts_ans["fact_citations"]) >= 1

                # sample 档按需抽样：先验证双表交集上限（目标表仅 summary 时请求 sample 须 403 且零模型调用）
                calls_before_sample_deny = len(invoked_targets)
                r_sample_deny = client.post(
                    chat_url,
                    headers=zhao_hdr,
                    json={"question": "抽样检查渠道销售明细异常记录", "evidence": src_evidence},
                )
                assert r_sample_deny.status_code == 403, r_sample_deny.text
                assert r_sample_deny.json()["detail"]["denied_reason"] == "policy_tier_insufficient"
                assert len(invoked_targets) == calls_before_sample_deny

                # 将目标表策略提升至 sample 后重试 -> 有界脱敏抽样放行、零隐藏列、零原手机号、零华南
                pv_t_up = client.get(f"{ANALYSIS}/datasets/{targets_ds_id}/policies", headers=admin_hdr).json()[
                    "version"
                ]
                assert (
                    client.put(
                        f"{ANALYSIS}/datasets/{targets_ds_id}/policies",
                        headers=admin_hdr,
                        json={
                            "version": pv_t_up,
                            "policies": [
                                {
                                    "grantee_type": "employee",
                                    "grantee_id": str(zhao_id),
                                    "effect": "allow",
                                    "row_scope_mode": "all_rows",
                                    "allowed_operations": ["read", "run", "combine"],
                                    "model_access_level": "sample",
                                },
                                {
                                    "grantee_type": "employee",
                                    "grantee_id": str(chen_id),
                                    "effect": "allow",
                                    "row_scope_mode": "all_rows",
                                    "allowed_operations": ["read"],
                                    "model_access_level": "schema",
                                },
                            ],
                        },
                    ).status_code
                    == 200
                )
                # 策略变更后旧凭据必须失效（422），重跑画布取得新凭据后再按 sample 档抽样
                r_old_ev = client.post(
                    chat_url,
                    headers=zhao_hdr,
                    json={"question": "抽样检查渠道销售明细异常记录", "evidence": src_evidence},
                )
                assert r_old_ev.status_code == 422, r_old_ev.text
                r_exec_2 = client.post(
                    f"{ANALYSIS}/canvases/{c_sales_id}/execute",
                    headers=zhao_hdr,
                    json={"version": 1, "run_id": str(uuid4()), "use_cache": False},
                )
                assert r_exec_2.status_code == 200, r_exec_2.text
                exec_nodes_2 = {n["node_id"]: n for n in r_exec_2.json()["nodes"]}
                agg_evidence = exec_nodes_2["agg_east"]["evidence"]
                src_evidence = exec_nodes_2["src_s"]["evidence"]

                payload_idx_before_sample = len(captured_payloads)
                r_sample = client.post(
                    chat_url,
                    headers=zhao_hdr,
                    json={"question": "抽样检查渠道销售明细异常记录", "evidence": src_evidence},
                )
                assert r_sample.status_code == 200, r_sample.text
                sample_ans = next(
                    e["data"] for e in _parse_sse_events(r_sample.text) if e.get("type") == "data-analysis-answer"
                )
                assert sample_ans["effective_model_access_level"] == "sample"
                assert sample_ans["data_scope_kind"] == "sample"
                assert sample_ans["sample_limitation"]
                sample_wire = "\n".join(captured_payloads[payload_idx_before_sample:])
                assert '"source":"sample_records"' in sample_wire
                assert "[手机号]" in sample_wire

                # --- 3D. 主备切换实时重验：正常切备成功 -> 停用备选模型后切备前实时重验立停（零备选调用） ---
                fail_primary_429 = True
                invoked_before_fb = len(invoked_targets)
                r_fb_ok = client.post(
                    chat_url,
                    headers=zhao_hdr,
                    json={"question": "解读本次汇总结果", "evidence": agg_evidence},
                )
                assert r_fb_ok.status_code == 200, r_fb_ok.text
                fb_calls = invoked_targets[invoked_before_fb:]
                assert any(p == AiProviderCode.DEEPSEEK.value for _, p in fb_calls)
                assert any(p == AiProviderCode.DASHSCOPE_CN.value for _, p in fb_calls)

                # 在主模型 429 瞬间停用备选模型 -> 切备前实时重验立即阻断，绝不向备选模型发请求
                def _disable_backup_live() -> None:
                    with plat_engine.begin() as conn:
                        conn.execute(
                            text("UPDATE ai_models SET enabled = false WHERE id = :mid"),
                            {"mid": backup_id},
                        )

                on_primary_429_hook.append(_disable_backup_live)
                invoked_before_block = len(invoked_targets)
                r_fb_block = client.post(
                    chat_url,
                    headers=zhao_hdr,
                    json={"question": "解读本次汇总结果", "evidence": agg_evidence},
                )
                on_primary_429_hook.clear()
                fail_primary_429 = False
                block_calls = invoked_targets[invoked_before_block:]
                assert all(p != AiProviderCode.DASHSCOPE_CN.value for _, p in block_calls), (
                    f"停用备选后严禁再调用备选模型，实际调用：{block_calls}"
                )
                assert r_fb_block.status_code != 200 or '"error"' in r_fb_block.text

                # 核对全流程外发报文零隐藏列值、零原手机号、零华南数据泄露
                joined_payloads = "\n".join(captured_payloads)
                for secret_val in ("91.50", "88.20", "77.77", "13800138001", "13900139003", "9000", "华南"):
                    assert secret_val not in joined_payloads, f"外发报文泄露受限信息：{secret_val}"

                # --- 3E. 提案升版过期拒绝（且不回传被隐藏元数据） ---
                r_save_v2 = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=zhao_hdr,
                    json={
                        "id": c_sales_id,
                        "name": "渠道销售华东分析画布v2",
                        "version": 1,
                        "definition": canvas_def,
                    },
                )
                assert r_save_v2.status_code == 200, r_save_v2.text
                r_stale_prop = client.post(
                    prop_url,
                    headers=zhao_hdr,
                    json={
                        "action": "accept",
                        "proposal_id": proposal_id,
                        "decision_id": str(uuid4()),
                        "base": b_confirm,
                    },
                )
                assert r_stale_prop.status_code == 200, r_stale_prop.text
                stale_body = r_stale_prop.json()
                assert stale_body["state"] in ("conflict", "expired")
                assert stale_body["stale"] is True
                assert not stale_body.get("field_bindings")

                # --- 3F. 模型访问记录全链路可追溯（成员本人 + 合规审核员视角） ---
                r_rec_self = client.get(RECORDS_URL, headers=zhao_hdr, params={"canvas_id": c_sales_id})
                assert r_rec_self.status_code == 200, r_rec_self.text
                self_items = r_rec_self.json()["items"]
                assert len(self_items) >= 3
                outcomes = {item["outcome"] for item in self_items}
                assert "ok" in outcomes
                assert "rate_limited" in outcomes
                assert "blocked" in outcomes
                assert any(item["attempt"] == "fallback" and item["outcome"] == "ok" for item in self_items)
                assert any(
                    item["attempt"] == "fallback" and item["dispatched_to_provider"] is False for item in self_items
                )

                # 合规审核员（陈静，具备 audit:log:read）未获画布读权前不可越权查该画布记录（404），
                # 授予画布只读协作者后（且已具数据集读权）可审计该画布全部访问记录
                r_rec_aud_denied = client.get(
                    RECORDS_URL,
                    headers=chen_hdr,
                    params={"canvas_id": c_sales_id, "scope": "tenant"},
                )
                assert r_rec_aud_denied.status_code == 404, r_rec_aud_denied.text

                r_share_aud = client.put(
                    f"{ANALYSIS}/internal-shares/canvas/{c_sales_id}",
                    headers=zhao_hdr,
                    json={
                        "expected_version": 2,
                        "items": [
                            {
                                "grantee_type": "employee",
                                "grantee_id": str(chen_id),
                                "can_view": True,
                                "can_interact": True,
                                "can_run": True,
                                "can_edit": False,
                                "can_export": True,
                                "can_reshare": False,
                            }
                        ],
                    },
                )
                assert r_share_aud.status_code == 200, r_share_aud.text

                r_rec_aud = client.get(
                    RECORDS_URL,
                    headers=chen_hdr,
                    params={"canvas_id": c_sales_id, "scope": "tenant"},
                )
                assert r_rec_aud.status_code == 200, r_rec_aud.text
                assert len(r_rec_aud.json()["items"]) == len(self_items)

                # 撤权反例：收回赵磊对渠道销售表的策略授权后，旧提案 inspect 与模型问答均被立即阻断
                pv_revoke = client.get(f"{ANALYSIS}/datasets/{sales_ds_id}/policies", headers=admin_hdr).json()[
                    "version"
                ]
                r_rev_pol = client.put(
                    f"{ANALYSIS}/datasets/{sales_ds_id}/policies",
                    headers=admin_hdr,
                    json={
                        "version": pv_revoke,
                        "policies": [
                            {
                                "grantee_type": "employee",
                                "grantee_id": str(chen_id),
                                "effect": "allow",
                                "row_scope_mode": "business_key",
                                "row_scope_config": {"filters": [{"column": "region", "values": ["华东"]}]},
                                "field_policies": {"secret_margin": "hide", "dealer_phone": "mask"},
                                "allowed_operations": ["read"],
                                "model_access_level": "schema",
                            }
                        ],
                    },
                )
                assert r_rev_pol.status_code == 200, r_rev_pol.text
                r_revoked_prop = client.post(
                    prop_url,
                    headers=zhao_hdr,
                    json={"action": "inspect", "base": b_confirm},
                )
                assert r_revoked_prop.status_code in (200, 403, 404), r_revoked_prop.text
                if r_revoked_prop.status_code == 200:
                    assert r_revoked_prop.json()["state"] in ("conflict", "expired")
                r_revoked_chat = client.post(
                    chat_url,
                    headers=zhao_hdr,
                    json={"question": "解读本次汇总结果", "evidence": agg_evidence},
                )
                assert r_revoked_chat.status_code in (403, 404) or '"error"' in r_revoked_chat.text
        finally:
            plat_engine.dispose()
            asyncio.run(cleanup_golden_sample(sample))
