"""Q2-10（#385）端到端验收 1：统一模型访问记录查询、主备/拦截区分、零明文零密钥与成员/审核员/跨租户权限边界。

严格使用真实 PG18 + FastAPI TestClient + `app.state.ai_inner_model_builder` 注入模拟模型，
全程零真实外发、零触碰业务库、零密钥泄露。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4

from fastapi.testclient import TestClient
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models import Model
from pydantic_ai.models.function import AgentInfo
from pydantic_ai.usage import RequestUsage
from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool

from app.ai.gateway import ResolvedModelTarget
from app.core.ai_deps import get_ai_inner_model_builder
from app.core.config_registry import ANALYSIS_MODEL_ACCESS_LEVELS_KEY
from app.db.ai_enums import AiProviderCode
from app.main import create_app
from tests.ai_overrides import set_ai_override
from tests.api.test_ai_chat_confirmations_and_retention_api import (
    _auth,
    _build_settings,
    _login_tenant,
    _make_streaming_model,
)
from tests.api.test_analysis_chat import ANALYSIS, CHAT, set_tenant_model_tier_grants
from tests.api.test_data_sources import _temporary_external_pg_db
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


def _create_ext_market_dataset_and_canvas(
    client: TestClient,
    admin_hdr: dict[str, str],
    *,
    biz_host: str,
    biz_port: int,
    biz_db: str,
    biz_user: str,
    biz_pass: str,
    table_name: str,
    project_name: str,
    dataset_name: str,
    canvas_name: str,
    member_entries: list[dict[str, str]] | None = None,
    policy_employee_ids: list[str] | None = None,
    policy_model_level: str = "detail",
) -> tuple[str, str, str, str]:
    """创建项目、外部只读数据集、显式五级策略（含隐藏列 secret_margin）与包含明细+汇总节点的画布。"""
    proj_r = client.post(
        f"{ANALYSIS}/projects",
        headers=admin_hdr,
        json={"name": project_name, "description": "Q2-10 模型访问记录验证项目"},
    )
    assert proj_r.status_code == 200, proj_r.text
    project_id = proj_r.json()["id"]

    if member_entries:
        proj_ver = proj_r.json()["version"]
        m_r = client.put(
            f"{ANALYSIS}/projects/{project_id}/members",
            headers=admin_hdr,
            json={"version": proj_ver, "members": member_entries},
        )
        assert m_r.status_code == 200, m_r.text

    ds_src = client.post(
        "/api/v1/tenant/data-sources",
        headers=admin_hdr,
        json={
            "code": f"ds_{uuid4().hex[:8]}",
            "name": f"{dataset_name}库",
            "db_kind": "postgresql",
            "host": biz_host,
            "port": biz_port,
            "database_name": biz_db,
            "schema_name": "public",
            "username": biz_user,
            "password": biz_pass,
            "ssl_mode": "disable",
            "allowed_tables": [table_name],
        },
    )
    assert ds_src.status_code == 201, ds_src.text
    source_id = ds_src.json()["id"]

    ds_save = client.post(
        f"{ANALYSIS}/datasets",
        headers=admin_hdr,
        json={
            "name": dataset_name,
            "project_id": project_id,
            "definition": {
                "kind": "external",
                "external": {
                    "source_id": source_id,
                    "table": table_name,
                    "person_related": False,
                    "columns": {
                        "region": "dimension",
                        "brand": "dimension",
                        "price": "measure",
                        "secret_margin": "measure",
                    },
                },
            },
        },
    )
    assert ds_save.status_code == 200, ds_save.text
    dataset_id = ds_save.json()["id"]

    policies: list[dict[str, Any]] = [
        {
            "grantee_type": "employee",
            "grantee_id": emp_id,
            "project_id": project_id,
            "effect": "allow",
            "row_scope_mode": "all_rows",
            "allowed_operations": ["read", "run", "edit", "combine", "export"],
            "model_access_level": policy_model_level,
            "field_policies": {"secret_margin": "hide"},
        }
        for emp_id in policy_employee_ids or []
    ]
    if policies:
        pv = client.get(f"{ANALYSIS}/datasets/{dataset_id}/policies", headers=admin_hdr).json()["version"]
        p_r = client.put(
            f"{ANALYSIS}/datasets/{dataset_id}/policies",
            headers=admin_hdr,
            json={"version": pv, "policies": policies},
        )
        assert p_r.status_code == 200, p_r.text

    c_r = client.post(
        f"{ANALYSIS}/canvases",
        headers=admin_hdr,
        json={
            "name": canvas_name,
            "project_id": project_id,
            "definition": {
                "schema_version": 2,
                "nodes": [
                    {
                        "id": "src_1",
                        "type": "dataset",
                        "config_version": 1,
                        "config": {"dataset_id": dataset_id},
                    },
                    {
                        "id": "agg_1",
                        "type": "aggregate",
                        "config_version": 1,
                        "config": {
                            "groups": ["region"],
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
    assert c_r.status_code == 200, c_r.text
    return project_id, source_id, dataset_id, c_r.json()["id"]


def _grant_role_permissions_to_employee(
    client: TestClient,
    admin_hdr: dict[str, str],
    *,
    role_code: str,
    role_name: str,
    permissions: list[str],
    employee_id: str,
    dept_id: str,
) -> None:
    role_r = client.post(
        "/api/v1/tenant/roles",
        headers=admin_hdr,
        json={
            "code": role_code,
            "name": role_name,
            "permission_codes": permissions,
            "data_scope": {"type": "all", "department_ids": []},
            "field_policies": [],
        },
    )
    assert role_r.status_code == 201, role_r.text
    role_id = role_r.json()["role_id"]
    assign_r = client.post(
        "/api/v1/tenant/roles/assignments",
        headers=admin_hdr,
        json={
            "employee_id": employee_id,
            "role_id": role_id,
            "department_id": dept_id,
        },
    )
    assert assign_r.status_code == 201, assign_r.text


def test_q2_10_model_access_records_lifecycle_fallback_and_preflight_blocks(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """贯通验收：成功、主备切换、备切重验拒绝、流前档位/配额/预算拦截精确区分，拦截零外发，零明文零密钥。"""
    secret_sentinel = "SECRET_ROW_VALUE_999888"
    with (
        temporary_platform_database(platform_admin_url) as (_, url),
        _temporary_external_pg_db(
            platform_admin_url,
            db_name=f"ext_q210_rec_{uuid4().hex[:8]}",
            init_sql=[
                "CREATE TABLE market_rec (region TEXT, brand TEXT, price NUMERIC, secret_margin NUMERIC)",
                (
                    "INSERT INTO market_rec VALUES "
                    f"('华东区', '{secret_sentinel}', 20, 9991), "
                    "('华东区', '品牌乙', 30, 9992), "
                    "('华南区', '品牌丙', 40, 9993)"
                ),
            ],
        ) as (biz_host, biz_port, biz_db, biz_user, biz_pass),
    ):
        sample = asyncio.run(build_golden_sample(url))
        tenant = sample.tenants["A"]
        settings = _build_settings(url, tmp_path)
        primary_id, backup_id = asyncio.run(
            _seed_primary_backup_v5_route(url, enc_key=settings.config_encryption_key.get_secret_value())
        )
        primary_behavior: list[Callable[[], None] | None] = [None]

        def _inner_builder(target: ResolvedModelTarget, _timeout: float) -> tuple[Model, None]:
            def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
                if target.model_id == primary_id and primary_behavior[0] is not None:
                    primary_behavior[0]()
                if info.output_tools:
                    return ModelResponse(
                        parts=[
                            ToolCallPart(
                                "final_result",
                                {
                                    "action_kind": "profile_schema",
                                    "source_node": "N1",
                                    "rationale": "检查市场表结构并核对可用维度度量。",
                                },
                            )
                        ],
                        usage=RequestUsage(input_tokens=300, output_tokens=150),
                    )
                if info.function_tools:
                    return ModelResponse(
                        parts=[ToolCallPart(info.function_tools[0].name, {})],
                        usage=RequestUsage(input_tokens=180, output_tokens=40),
                    )
                raw = repr(messages)
                if '"sample_inspect"' in raw:
                    return ModelResponse(
                        parts=[TextPart("sample_inspect")],
                        usage=RequestUsage(input_tokens=200, output_tokens=60),
                    )
                return ModelResponse(
                    parts=[TextPart("facts")],
                    usage=RequestUsage(input_tokens=220, output_tokens=80),
                )

            return _make_streaming_model(respond), None

        app = create_app(settings=settings)
        set_ai_override(app, get_ai_inner_model_builder, _inner_builder)
        p_engine = create_engine(url, poolclass=NullPool)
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
                admin_emp_id = client.get("/api/v1/session/me", headers=admin_hdr).json()["employee"]["employee_id"]
                _proj_id, _src_id, ds_id, canvas_id = _create_ext_market_dataset_and_canvas(
                    client,
                    admin_hdr,
                    biz_host=biz_host,
                    biz_port=biz_port,
                    biz_db=biz_db,
                    biz_user=biz_user,
                    biz_pass=biz_pass,
                    table_name="market_rec",
                    project_name="模型访问记录项目",
                    dataset_name="市场采价表",
                    canvas_name="市场采价画布",
                    policy_employee_ids=[admin_emp_id],
                    policy_model_level="detail",
                )
                set_tenant_model_tier_grants(client, admin_hdr, {primary_id: "sample", backup_id: "sample"})
                _set_tenant_setting(client, admin_hdr, ANALYSIS_MODEL_ACCESS_LEVELS_KEY, "schema,summary,sample")

                run_r = client.post(f"{ANALYSIS}/canvases/{canvas_id}/execute", headers=admin_hdr, json={"version": 1})
                assert run_r.status_code == 200, run_r.text
                nodes = {n["node_id"]: n for n in run_r.json()["nodes"]}
                agg_ev = nodes["agg_1"]["evidence"]
                src_ev = nodes["src_1"]["evidence"]
                assert agg_ev
                assert src_ev

                conv_r = client.post(CHAT, headers=admin_hdr, json={"canvas_id": canvas_id})
                assert conv_r.status_code == 201, conv_r.text
                conv_id = conv_r.json()["conversation_id"]

                # 1. 分析对话主用成功（dispatched_to_provider=True, attempt=primary, outcome=ok, group_count>0）
                ok_chat = client.post(
                    f"{CHAT}/{conv_id}/chat",
                    headers=admin_hdr,
                    json={"question": "解读本次汇总结果", "evidence": agg_ev},
                )
                assert ok_chat.status_code == 200, ok_chat.text

                # 2. 主模型 503 触发备切成功（primary upstream_failed + fallback passed）
                def _raise_503() -> None:
                    raise ModelHTTPError(status_code=503, model_name="deepseek-chat")

                primary_behavior[0] = _raise_503
                fb_chat = client.post(
                    f"{CHAT}/{conv_id}/chat",
                    headers=admin_hdr,
                    json={"question": "解读本次汇总结果", "evidence": agg_ev},
                )
                assert fb_chat.status_code == 200, fb_chat.text

                # 3. 主模型 429 切备但备选档位不足（仅 schema）-> fallback_denied 且 dispatched_to_provider=False
                set_tenant_model_tier_grants(client, admin_hdr, {primary_id: "sample", backup_id: "schema"})

                def _raise_429() -> None:
                    raise ModelHTTPError(status_code=429, model_name="deepseek-chat")

                primary_behavior[0] = _raise_429
                fb_denied = client.post(
                    f"{CHAT}/{conv_id}/chat",
                    headers=admin_hdr,
                    json={"question": "抽样检查异常记录和脏值", "evidence": src_ev},
                )
                assert fb_denied.status_code == 200, fb_denied.text
                primary_behavior[0] = None

                # 4. 租户关闭 sample 档位 -> prepare_analysis_chat 早期拦截（403）写入 preflight 零外发记录
                _set_tenant_setting(client, admin_hdr, ANALYSIS_MODEL_ACCESS_LEVELS_KEY, "schema,summary")
                early_denied = client.post(
                    f"{CHAT}/{conv_id}/chat",
                    headers=admin_hdr,
                    json={"question": "抽样检查异常记录和脏值", "evidence": src_ev},
                )
                assert early_denied.status_code == 403, early_denied.text
                assert early_denied.json()["detail"]["denied_reason"] == "tenant_tier_not_allowed"

                # 普通 422 输入校验失败不应误写为模型访问记录
                before_422 = client.get(RECORDS_URL, headers=admin_hdr, params={"conversation_id": conv_id}).json()[
                    "total"
                ]
                bad_input = client.post(
                    f"{CHAT}/{conv_id}/chat",
                    headers=admin_hdr,
                    json={"question": "解读本次汇总结果", "evidence": None},
                )
                assert bad_input.status_code == 422, bad_input.text
                after_422 = client.get(RECORDS_URL, headers=admin_hdr, params={"conversation_id": conv_id}).json()[
                    "total"
                ]
                assert after_422 == before_422

                # 5. 自主探索成功一步 + 达到步数上限预算拦截（dispatched_to_provider=False, denied_budget）
                set_tenant_model_tier_grants(client, admin_hdr, {primary_id: "summary", backup_id: "summary"})
                t_r = client.post(
                    f"{ANALYSIS}/autonomous/tasks",
                    headers=admin_hdr,
                    json={"canvas_id": canvas_id, "goal": "核查市场采价结构", "max_steps": 1, "token_budget": 2000},
                )
                assert t_r.status_code == 200, t_r.text
                task_id = t_r.json()["id"]
                s1 = client.post(f"{ANALYSIS}/autonomous/tasks/{task_id}/step", headers=admin_hdr, json={})
                assert s1.status_code == 200, s1.text
                s2 = client.post(f"{ANALYSIS}/autonomous/tasks/{task_id}/step", headers=admin_hdr, json={})
                assert s2.status_code in (400, 422, 429)
                assert s2.json()["code"] == "ANALYSIS_LIMIT"

                # 5b. 主动洞察成功生成并可按预分配 task_id 查到 access_scope=proactive_insight 记录
                pro_r = client.post(
                    f"{ANALYSIS}/canvases/{canvas_id}/proactive-insights",
                    headers=admin_hdr,
                    json={"goal": "巡检市场采价结构与潜在风险"},
                )
                assert pro_r.status_code == 200, pro_r.text
                pro_task_id = pro_r.json()["task_id"]
                assert pro_task_id is not None
                pro_recs = client.get(RECORDS_URL, headers=admin_hdr, params={"task_id": pro_task_id}).json()["items"]
                assert any(
                    it["access_scope"] == "proactive_insight"
                    and it["task_id"] == pro_task_id
                    and it["dispatched_to_provider"] is True
                    and it["outcome"] == "ok"
                    and it["input_tokens"] > 0
                    for it in pro_recs
                ), pro_recs

                # 6. 平台月配额耗尽流前拦截（dispatched_to_provider=False, recheck_result=denied_quota）
                with p_engine.begin() as conn:
                    conn.execute(text("UPDATE plans SET ai_monthly_token_quota = 1"))
                quota_blocked = client.post(
                    f"{CHAT}/{conv_id}/chat",
                    headers=admin_hdr,
                    json={"question": "解读本次汇总结果", "evidence": agg_ev},
                )
                assert quota_blocked.status_code in (402, 403, 429), quota_blocked.text
                assert quota_blocked.json()["code"] == "PLAN_LIMIT_EXCEEDED"

                # === 查询与断言全部记录 ===
                all_resp = client.get(
                    RECORDS_URL,
                    headers=admin_hdr,
                    params={"canvas_id": canvas_id, "page_size": 100},
                )
                assert all_resp.status_code == 200, all_resp.text
                body = all_resp.json()
                items = body["items"]
                assert body["total"] == len(items)
                assert len(items) >= 7
                assert body["can_audit_tenant"] is True

                # 区分：成功主用、成功备切、备切重验被拒、早期档位拦截、预算拦截、配额拦截
                assert any(
                    it["access_scope"] == "analysis_chat"
                    and it["attempt"] == "primary"
                    and it["dispatched_to_provider"] is True
                    and it["outcome"] == "ok"
                    and it["recheck_result"] == "passed"
                    and it["effective_model_access_level"] == "summary"
                    and it["group_count"] > 0
                    and it["payload_bytes"] > 0
                    and it["input_tokens"] > 0
                    and Decimal(it["cost_cny"]) > Decimal("0")
                    and f"dataset:{ds_id}" in it["source_ids"]
                    for it in items
                ), items
                assert any(
                    it["attempt"] == "fallback"
                    and it["dispatched_to_provider"] is True
                    and it["outcome"] == "ok"
                    and it["recheck_result"] == "passed"
                    and it["provider_code"] == AiProviderCode.DASHSCOPE_CN.value
                    and it["model_id"] == str(backup_id)
                    for it in items
                ), items
                assert any(
                    it["attempt"] == "fallback"
                    and it["dispatched_to_provider"] is False
                    and it["recheck_result"] == "fallback_denied"
                    and it["effective_model_access_level"] == "none"
                    and it["payload_bytes"] == 0
                    and it["input_tokens"] == 0
                    and it["output_tokens"] == 0
                    and Decimal(it["cost_cny"]) == Decimal("0")
                    for it in items
                ), items
                assert any(
                    it["conversation_id"] == conv_id
                    and it["attempt"] == "preflight"
                    and it["dispatched_to_provider"] is False
                    and it["outcome"] == "blocked"
                    and it["recheck_result"] == "denied_tier"
                    and it["denied_reason"] == "tenant_tier_not_allowed"
                    and it["payload_bytes"] == 0
                    and it["input_tokens"] == 0
                    for it in items
                ), items
                assert any(
                    it["conversation_id"] == conv_id
                    and it["attempt"] == "preflight"
                    and it["dispatched_to_provider"] is False
                    and it["outcome"] == "blocked"
                    and it["recheck_result"] == "denied_quota"
                    and it["denied_reason"] == "ai_monthly_tokens"
                    and it["payload_bytes"] == 0
                    for it in items
                ), items

                # 按 task_id 过滤自主探索成功与预算拦截记录
                task_recs = client.get(RECORDS_URL, headers=admin_hdr, params={"task_id": task_id}).json()["items"]
                assert any(
                    it["access_scope"] == "autonomous_explore"
                    and it["dispatched_to_provider"] is True
                    and it["outcome"] == "ok"
                    and it["input_tokens"] == 300
                    and it["output_tokens"] == 150
                    for it in task_recs
                ), task_recs
                assert any(
                    it["access_scope"] == "autonomous_explore"
                    and it["attempt"] == "preflight"
                    and it["dispatched_to_provider"] is False
                    and it["outcome"] == "blocked"
                    and it["recheck_result"] == "denied_budget"
                    and it["payload_bytes"] == 0
                    for it in task_recs
                ), task_recs

                # 铁律检查：任何未外发记录绝对零字节、零行数、零 Token、档位 none
                for it in items:
                    if not it["dispatched_to_provider"]:
                        assert it["effective_model_access_level"] == "none"
                        assert it["payload_bytes"] == 0
                        assert it["group_count"] == 0
                        assert it["sample_row_count"] == 0
                        assert it["input_tokens"] == 0
                        assert it["output_tokens"] == 0
                        assert Decimal(it["cost_cny"]) == Decimal("0")

                # 反例 1：全量响应零 API 密钥、零业务原始行、零隐藏列名、零机密单元格值
                serialized = json.dumps(body, ensure_ascii=False)
                for forbidden in (
                    "sk-test-q209",
                    "sk-",
                    secret_sentinel,
                    "secret_margin",
                    "机密毛利",
                    "9991",
                    "9992",
                    "华东区",
                    "市场采价表",
                ):
                    assert forbidden not in serialized, f"模型访问记录泄露敏感信息：{forbidden}"
        finally:
            p_engine.dispose()
            asyncio.run(cleanup_golden_sample(sample))


def test_q2_10_model_access_records_member_auditor_revocation_and_cross_tenant(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """反例 2 验收：普通成员仅看本人受权画布、合规审核员仍受画布与来源权限约束、撤权即时拒绝、跨租户物理隔离。"""
    with (
        temporary_platform_database(platform_admin_url) as (_, url),
        _temporary_external_pg_db(
            platform_admin_url,
            db_name=f"ext_q210_acl_{uuid4().hex[:8]}",
            init_sql=[
                "CREATE TABLE market_p1 (region TEXT, brand TEXT, price NUMERIC, secret_margin NUMERIC)",
                "INSERT INTO market_p1 VALUES ('华东区', '品牌甲', 20, 101), ('华东区', '品牌乙', 30, 102)",
                "CREATE TABLE market_p2 (region TEXT, brand TEXT, price NUMERIC, secret_margin NUMERIC)",
                "INSERT INTO market_p2 VALUES ('华南区', '品牌丙', 50, 201), ('华南区', '品牌丁', 60, 202)",
            ],
        ) as (biz_host, biz_port, biz_db, biz_user, biz_pass),
    ):
        sample = asyncio.run(build_golden_sample(url))
        tenant_a = sample.tenants["A"]
        tenant_b = sample.tenants["B"]
        settings = _build_settings(url, tmp_path)
        primary_id, backup_id = asyncio.run(
            _seed_primary_backup_v5_route(url, enc_key=settings.config_encryption_key.get_secret_value())
        )

        def _inner_builder(_target: ResolvedModelTarget, _timeout: float) -> tuple[Model, None]:
            def respond(_messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
                if info.output_tools:
                    return ModelResponse(
                        parts=[
                            ToolCallPart(
                                "final_result",
                                {"action_kind": "profile_schema", "source_node": "N1", "rationale": "核查结构。"},
                            )
                        ],
                        usage=RequestUsage(input_tokens=150, output_tokens=50),
                    )
                if info.function_tools:
                    return ModelResponse(
                        parts=[ToolCallPart(info.function_tools[0].name, {})],
                        usage=RequestUsage(input_tokens=100, output_tokens=30),
                    )
                return ModelResponse(parts=[TextPart("graph")], usage=RequestUsage(input_tokens=100, output_tokens=40))

            return _make_streaming_model(respond), None

        app = create_app(settings=settings)
        set_ai_override(app, get_ai_inner_model_builder, _inner_builder)
        try:
            with TestClient(app, base_url="https://testserver") as client:
                admin_a_hdr = _auth(
                    _login_tenant(
                        client,
                        username=tenant_a.initial_admin_username,
                        password=GOLDEN_ACCOUNT_PASSWORD,
                        tenant_id=tenant_a.tenant_id,
                    )
                )
                admin_b_hdr = _auth(
                    _login_tenant(
                        client,
                        username=tenant_b.initial_admin_username,
                        password=GOLDEN_ACCOUNT_PASSWORD,
                        tenant_id=tenant_b.tenant_id,
                    )
                )
                set_tenant_model_tier_grants(client, admin_a_hdr, {primary_id: "summary", backup_id: "summary"})

                # 查出租户 A 的两个普通业务员工（分别作为普通成员 B 与受权合规审核员 U）
                admin_a_emp = client.get("/api/v1/session/me", headers=admin_a_hdr).json()["employee"]["employee_id"]
                root_dept_id = str(next(iter(tenant_a.departments.values())))
                tenant_a_users = [
                    acc
                    for acc in sample.accounts.values()
                    if "A" in acc.employee_ids_by_tenant and acc.username != tenant_a.initial_admin_username
                ]
                assert len(tenant_a_users) >= 2

                member_b_hdr = _auth(
                    _login_tenant(
                        client,
                        username=tenant_a_users[0].username,
                        password=GOLDEN_ACCOUNT_PASSWORD,
                        tenant_id=tenant_a.tenant_id,
                    )
                )
                member_b_emp = client.get("/api/v1/session/me", headers=member_b_hdr).json()["employee"]["employee_id"]

                auditor_u_hdr = _auth(
                    _login_tenant(
                        client,
                        username=tenant_a_users[1].username,
                        password=GOLDEN_ACCOUNT_PASSWORD,
                        tenant_id=tenant_a.tenant_id,
                    )
                )
                auditor_u_emp = client.get("/api/v1/session/me", headers=auditor_u_hdr).json()["employee"][
                    "employee_id"
                ]

                _grant_role_permissions_to_employee(
                    client,
                    admin_a_hdr,
                    role_code="q210_member_b",
                    role_name="Q2-10 普通成员",
                    permissions=[
                        "analysis:canvas:read",
                        "analysis:canvas:execute",
                        "analysis:dataset:read",
                        "ai:assistant:use",
                    ],
                    employee_id=member_b_emp,
                    dept_id=root_dept_id,
                )
                _grant_role_permissions_to_employee(
                    client,
                    admin_a_hdr,
                    role_code="q210_auditor_u",
                    role_name="Q2-10 合规审核员",
                    permissions=[
                        "analysis:canvas:read",
                        "analysis:dataset:read",
                        "audit:log:read",
                    ],
                    employee_id=auditor_u_emp,
                    dept_id=root_dept_id,
                )

                # 项目 1（画布 C1 / 数据集 D1）：admin_a + member_b + auditor_u 均具备读权
                proj1_id, _, ds1_id, canvas1_id = _create_ext_market_dataset_and_canvas(
                    client,
                    admin_a_hdr,
                    biz_host=biz_host,
                    biz_port=biz_port,
                    biz_db=biz_db,
                    biz_user=biz_user,
                    biz_pass=biz_pass,
                    table_name="market_p1",
                    project_name="项目一",
                    dataset_name="市场表一",
                    canvas_name="画布一",
                    member_entries=[
                        {"grantee_type": "employee", "grantee_id": admin_a_emp, "role": "owner"},
                        {"grantee_type": "employee", "grantee_id": member_b_emp, "role": "analyst"},
                        {"grantee_type": "employee", "grantee_id": auditor_u_emp, "role": "viewer"},
                    ],
                    policy_employee_ids=[admin_a_emp, member_b_emp, auditor_u_emp],
                    policy_model_level="summary",
                )
                # 项目 2（画布 C2 / 数据集 D2）：仅 admin_a 具备权限（member_b 与 auditor_u 均非项目成员且无 D2 读权）
                _proj2_id, _, _ds2_id, canvas2_id = _create_ext_market_dataset_and_canvas(
                    client,
                    admin_a_hdr,
                    biz_host=biz_host,
                    biz_port=biz_port,
                    biz_db=biz_db,
                    biz_user=biz_user,
                    biz_pass=biz_pass,
                    table_name="market_p2",
                    project_name="私密项目二",
                    dataset_name="市场表二",
                    canvas_name="私密画布二",
                    policy_employee_ids=[admin_a_emp],
                    policy_model_level="summary",
                )

                # admin_a 在 C1 和 C2 均触发模型访问；member_b 在 C1 触发自己的对话
                t1 = client.post(
                    f"{ANALYSIS}/autonomous/tasks",
                    headers=admin_a_hdr,
                    json={"canvas_id": canvas1_id, "goal": "盘点画布一"},
                ).json()["id"]
                assert (
                    client.post(f"{ANALYSIS}/autonomous/tasks/{t1}/step", headers=admin_a_hdr, json={}).status_code
                    == 200
                )
                t2 = client.post(
                    f"{ANALYSIS}/autonomous/tasks",
                    headers=admin_a_hdr,
                    json={"canvas_id": canvas2_id, "goal": "盘点私密画布二"},
                ).json()["id"]
                assert (
                    client.post(f"{ANALYSIS}/autonomous/tasks/{t2}/step", headers=admin_a_hdr, json={}).status_code
                    == 200
                )
                conv_a = client.post(CHAT, headers=admin_a_hdr, json={"canvas_id": canvas1_id}).json()[
                    "conversation_id"
                ]
                assert (
                    client.post(
                        f"{CHAT}/{conv_a}/chat", headers=admin_a_hdr, json={"question": "解释当前画布结构"}
                    ).status_code
                    == 200
                )
                conv_b = client.post(CHAT, headers=member_b_hdr, json={"canvas_id": canvas1_id}).json()[
                    "conversation_id"
                ]
                assert (
                    client.post(
                        f"{CHAT}/{conv_b}/chat", headers=member_b_hdr, json={"question": "解释当前画布结构"}
                    ).status_code
                    == 200
                )

                # --- 普通成员 B 权限边界 ---
                b_mine = client.get(RECORDS_URL, headers=member_b_hdr, params={"canvas_id": canvas1_id})
                assert b_mine.status_code == 200, b_mine.text
                assert b_mine.json()["can_audit_tenant"] is False
                assert b_mine.json()["total"] >= 1
                assert all(it["employee_id"] == member_b_emp for it in b_mine.json()["items"])
                # 普通成员 B 禁止切全租户视角、禁止按他人 employee_id / task_id / conversation_id / 无权画布 C2 查询
                assert client.get(RECORDS_URL, headers=member_b_hdr, params={"scope": "tenant"}).status_code == 403
                assert (
                    client.get(RECORDS_URL, headers=member_b_hdr, params={"employee_id": admin_a_emp}).status_code
                    == 403
                )
                assert client.get(RECORDS_URL, headers=member_b_hdr, params={"task_id": t1}).status_code == 404
                assert (
                    client.get(RECORDS_URL, headers=member_b_hdr, params={"conversation_id": conv_a}).status_code == 404
                )
                assert (
                    client.get(RECORDS_URL, headers=member_b_hdr, params={"canvas_id": canvas2_id}).status_code == 404
                )

                # --- 受权合规审核员 U 权限边界（必须同时检查当前画布与来源读权！）---
                u_c1 = client.get(
                    RECORDS_URL,
                    headers=auditor_u_hdr,
                    params={"scope": "tenant", "canvas_id": canvas1_id},
                )
                assert u_c1.status_code == 200, u_c1.text
                assert u_c1.json()["can_audit_tenant"] is True
                u_c1_emps = {it["employee_id"] for it in u_c1.json()["items"]}
                assert admin_a_emp in u_c1_emps
                assert member_b_emp in u_c1_emps

                # 审核员 U 无权看私密画布 C2 -> 显式查 C2 必须 404，通用列表绝不能漏出 C2 记录！
                assert (
                    client.get(
                        RECORDS_URL,
                        headers=auditor_u_hdr,
                        params={"scope": "tenant", "canvas_id": canvas2_id},
                    ).status_code
                    == 404
                )
                u_all = client.get(RECORDS_URL, headers=auditor_u_hdr, params={"scope": "tenant"})
                assert u_all.status_code == 200, u_all.text
                assert all(it["canvas_id"] != canvas2_id for it in u_all.json()["items"])
                assert any(it["canvas_id"] == canvas1_id for it in u_all.json()["items"])

                # 收回审核员 U 对数据集 D1 的读权（仍留在项目一中）-> 查 C1 立即 403，通用列表立即隐藏 C1！
                pv1 = client.get(f"{ANALYSIS}/datasets/{ds1_id}/policies", headers=admin_a_hdr).json()["version"]
                revoke_d1 = client.put(
                    f"{ANALYSIS}/datasets/{ds1_id}/policies",
                    headers=admin_a_hdr,
                    json={
                        "version": pv1,
                        "policies": [
                            {
                                "grantee_type": "employee",
                                "grantee_id": emp_id,
                                "project_id": proj1_id,
                                "effect": "allow",
                                "row_scope_mode": "all_rows",
                                "allowed_operations": ["read", "run", "edit", "combine", "export"],
                                "model_access_level": "summary",
                                "field_policies": {"secret_margin": "hide"},
                            }
                            for emp_id in (admin_a_emp, member_b_emp)
                        ],
                    },
                )
                assert revoke_d1.status_code == 200, revoke_d1.text
                assert (
                    client.get(
                        RECORDS_URL,
                        headers=auditor_u_hdr,
                        params={"scope": "tenant", "canvas_id": canvas1_id},
                    ).status_code
                    == 403
                )
                u_after_revoke = client.get(RECORDS_URL, headers=auditor_u_hdr, params={"scope": "tenant"}).json()
                assert all(it["canvas_id"] != canvas1_id for it in u_after_revoke["items"])

                # 收回普通成员 B 的项目一成员资格 -> 查 C1 立即 404，通用列表立即隐藏 C1！
                proj1_list = client.get(f"{ANALYSIS}/projects", headers=admin_a_hdr).json()["items"]
                proj1_ver = next(p["version"] for p in proj1_list if p["id"] == proj1_id)
                revoke_b = client.put(
                    f"{ANALYSIS}/projects/{proj1_id}/members",
                    headers=admin_a_hdr,
                    json={
                        "version": proj1_ver,
                        "members": [{"grantee_type": "employee", "grantee_id": admin_a_emp, "role": "owner"}],
                    },
                )
                assert revoke_b.status_code == 200, revoke_b.text
                assert (
                    client.get(RECORDS_URL, headers=member_b_hdr, params={"canvas_id": canvas1_id}).status_code == 404
                )
                b_after_revoke = client.get(RECORDS_URL, headers=member_b_hdr).json()
                assert all(it["canvas_id"] != canvas1_id for it in b_after_revoke["items"])

                # --- 跨租户物理隔离：租户 B 全权管理员拿租户 A 对象 ID 查询一律 404，通用列表零租户 A 数据 ---
                assert (
                    client.get(
                        RECORDS_URL, headers=admin_b_hdr, params={"scope": "tenant", "canvas_id": canvas1_id}
                    ).status_code
                    == 404
                )
                assert (
                    client.get(RECORDS_URL, headers=admin_b_hdr, params={"scope": "tenant", "task_id": t1}).status_code
                    == 404
                )
                assert (
                    client.get(
                        RECORDS_URL, headers=admin_b_hdr, params={"scope": "tenant", "conversation_id": conv_a}
                    ).status_code
                    == 404
                )
                b_tenant_all = client.get(RECORDS_URL, headers=admin_b_hdr, params={"scope": "tenant"}).json()
                assert b_tenant_all["total"] == 0
                assert b_tenant_all["items"] == []
        finally:
            asyncio.run(cleanup_golden_sample(sample))
