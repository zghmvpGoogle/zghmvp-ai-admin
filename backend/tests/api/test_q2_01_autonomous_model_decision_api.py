"""Q2-01（#376）首个纵向切片 TDD 验收测试：自主探索与主动洞察接入真实核准模型网关自主决策。

严格使用真实 PG18 + FastAPI TestClient + app.state.ai_inner_model_builder 注入 FunctionModel，
验证完整生产路径（路由解析 -> 版本化受锁 v4 提示词 -> 批准代号 D/N/F/M/V 白名单外发 -> GatewayModel ->
额度预留结算 -> AiModelCall 计量 -> AI_ANALYSIS_EGRESS 审计 -> 受控 Plan 校验 -> 隔离工作副本），
禁止真实外发与跳过安全门禁。
"""

from __future__ import annotations

import asyncio
import base64
import json
import secrets
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from fastapi.testclient import TestClient
from pydantic import SecretStr
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.usage import RequestUsage
from sqlalchemy.engine import make_url

from app.ai.prompts import get_default_prompt_version, get_prompt_version
from app.core.ai_deps import get_ai_inner_model_builder
from app.core.secret_box import generate_encryption_key
from app.core.settings import AppEnv, Settings
from app.db.ai_enums import AiModelCallOutcome, AiScene
from app.db.platform.ai import AiPlatformSceneRoute
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.tenant.ai import AiModelCall
from app.db.tenant.analysis import (
    AnalysisAutonomousMode,
    AnalysisAutonomousStatus,
    AnalysisAutonomousStep,
    AnalysisAutonomousStepStatus,
    AnalysisAutonomousTask,
)
from app.db.tenant.audit import TenantAuditEvent
from app.main import create_app
from app.tenancy import TenantEnginePool, dispose_all_tenant_engines, open_tenant_session
from tests.ai_overrides import set_ai_override
from tests.api.test_ai_chat_confirmations_and_retention_api import _seed_ai_chat_route
from tests.api.test_analysis_chat import set_tenant_model_tier_grants
from tests.conftest import TEST_STORAGE_ROOT, temporary_platform_database
from tests.fixtures.permission_matrix_sample import (
    GOLDEN_ACCOUNT_PASSWORD,
    build_golden_sample,
    cleanup_golden_sample,
)


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "X-Requested-With": "XMLHttpRequest"}


def _login_tenant(client: TestClient, *, username: str, tenant_id: UUID) -> str:
    client.cookies.clear()
    r1 = client.post("/api/v1/session/login", json={"login": username, "password": GOLDEN_ACCOUNT_PASSWORD})
    assert r1.status_code == 200, r1.text
    r2 = client.post(
        "/api/v1/session/tenant",
        headers=_headers(r1.json()["access_token"]),
        json={"tenant_id": str(tenant_id)},
    )
    assert r2.status_code == 200, r2.text
    client.cookies.clear()
    return str(r2.json()["access_token"])


def _make_structured_function_model(
    decide: Callable[[list[ModelMessage], AgentInfo], dict[str, Any]],
    *,
    input_tokens: int = 240,
    output_tokens: int = 95,
) -> FunctionModel:
    """构造返回 Pydantic AI 结构化输出工具（final_result）或纯文本 JSON 的 FunctionModel。"""

    def _responder(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        payload = decide(messages, info)
        output_tools = list(info.output_tools or ())
        if output_tools:
            tool_name = output_tools[0].name
            return ModelResponse(
                parts=[ToolCallPart(tool_name=tool_name, args=payload, tool_call_id="call_q2_01")],
                usage=RequestUsage(input_tokens=input_tokens, output_tokens=output_tokens),
            )
        return ModelResponse(
            parts=[TextPart(json.dumps(payload, ensure_ascii=False))],
            usage=RequestUsage(input_tokens=input_tokens, output_tokens=output_tokens),
        )

    return FunctionModel(_responder)


def _extract_system_and_user_texts(messages: list[ModelMessage]) -> tuple[str, str]:
    sys_text = ""
    user_text = ""
    for msg in messages:
        for part in getattr(msg, "parts", ()):
            kind = getattr(part, "part_kind", "")
            if kind == "system-prompt":
                sys_text = str(getattr(part, "content", ""))
            elif kind == "user-prompt":
                user_text = str(getattr(part, "content", ""))
    return sys_text, user_text


def _build_market_csv() -> str:
    return (
        "collect_id,region,brand,month,price\n"
        "R1,华东,BrandA,2026-01,10\n"
        "R2,华东,BrandA,2026-02,20\n"
        "R1,华东,BrandA,2026-01,10\n"
        "R3,华南,BrandB,2026-02,30\n"
    )


async def _fetch_model_calls_and_egress_audits(
    platform_url: str,
    tenant_id: UUID,
) -> tuple[list[AiModelCall], list[TenantAuditEvent]]:
    engine = create_platform_engine(platform_url)
    factory = create_platform_session_factory(engine)
    pool = TenantEnginePool()
    try:
        async with (
            factory() as ps,
            open_tenant_session(tenant_id, platform_session=ps, engine_pool=pool) as ts,
        ):
            calls = list((await ts.scalars(sa.select(AiModelCall).order_by(AiModelCall.id.asc()))).all())
            audits = list(
                (
                    await ts.scalars(
                        sa.select(TenantAuditEvent)
                        .where(TenantAuditEvent.action == "ai.analysis_egress")
                        .order_by(TenantAuditEvent.id.asc())
                    )
                ).all()
            )
            return calls, audits
    finally:
        await pool.dispose_all()
        await engine.dispose()


async def _set_analysis_chat_prompt_version(platform_url: str, version: str) -> None:
    engine = create_platform_engine(platform_url)
    factory = create_platform_session_factory(engine)
    try:
        async with factory() as ps, ps.begin():
            await ps.execute(
                sa.update(AiPlatformSceneRoute)
                .where(AiPlatformSceneRoute.scene == AiScene.ANALYSIS_CHAT)
                .values(prompt_version=version)
            )
    finally:
        await engine.dispose()


async def _insert_legacy_pre_q2_01_task(
    platform_url: str,
    *,
    tenant_id: UUID,
    canvas_id: UUID,
    owner_account_id: UUID,
    owner_employee_id: UUID,
    working_plan: dict[str, Any],
) -> UUID:
    """模拟升级前存量历史任务与步骤（evidence_json 不含模型决策新字段）。"""
    engine = create_platform_engine(platform_url)
    factory = create_platform_session_factory(engine)
    pool = TenantEnginePool()
    legacy_task_id = uuid4()
    now = datetime.now(UTC)
    try:
        async with (
            factory() as ps,
            open_tenant_session(tenant_id, platform_session=ps, engine_pool=pool) as ts,
        ):
            ts.add(
                AnalysisAutonomousTask(
                    id=legacy_task_id,
                    canvas_id=canvas_id,
                    project_id=None,
                    goal="升级前历史自主探索任务",
                    mode=AnalysisAutonomousMode.AUTONOMOUS.value,
                    status=AnalysisAutonomousStatus.COMPLETED.value,
                    max_steps=4,
                    used_steps=1,
                    token_budget=10000,
                    used_tokens=450,
                    estimated_cost_micro_usd=1350,
                    model_access_level_ceiling="summary",
                    working_plan_json=working_plan,
                    base_canvas_version=1,
                    findings_json=[
                        {
                            "category": "fact",
                            "title": "历史结构盘点完成",
                            "detail": "升级前存量步骤仅包含旧字段，未记录 decision_source。",
                            "evidence_node_id": "src",
                            "confidence": "high",
                            "execution_verified": False,
                        }
                    ],
                    applied_to_draft=False,
                    owner_account_id=owner_account_id,
                    owner_employee_id=owner_employee_id,
                    version=2,
                    created_at=now,
                    updated_at=now,
                    finished_at=now,
                )
            )
            await ts.flush()
            ts.add(
                AnalysisAutonomousStep(
                    id=uuid4(),
                    task_id=legacy_task_id,
                    step_no=1,
                    action_kind="profile_schema",
                    status=AnalysisAutonomousStepStatus.COMPLETED.value,
                    summary="升级前存量结构探查步骤",
                    plan_before_json=working_plan,
                    plan_after_json=working_plan,
                    evidence_json={
                        "action_kind": "profile_schema",
                        "nodes_executed": False,
                        "tokens_accounting_mode": "estimated",
                    },
                    tokens_used=450,
                    created_at=now,
                )
            )
            await ts.commit()
            return legacy_task_id
    finally:
        await pool.dispose_all()
        await engine.dispose()


def test_q2_01_autonomous_steps_driven_by_approved_model_gateway_not_fixed_sequence(
    platform_admin_url: str,
) -> None:
    """核心纵向切片验收：批准代号外发 + 版本化 v4 提示词 + 不同模型同目标决策不同分支 + 存量旧任务共存。"""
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
        _ = make_url(p_url)
        try:
            with TestClient(app, base_url="https://testserver") as client:
                tok = _login_tenant(
                    client,
                    username=tenant_a.initial_admin_username,
                    tenant_id=tenant_a.tenant_id,
                )
                hdr = _headers(tok)

                # 准备带敏感识别名称的持久化市场采集文件集与含业务别名 label 的基线画布
                secret_dataset_name = "绝密市场门店采价原表"
                secret_node_alias = "华东VIP客户绝密别名节点"
                ds_resp = client.post(
                    "/api/v1/tenant/analysis/datasets/file",
                    headers=hdr,
                    json={
                        "name": secret_dataset_name,
                        "original_filename": "q2_01_market.csv",
                        "batch_label": "首批",
                        "xlsx": base64.b64encode(_build_market_csv().encode("utf-8")).decode("ascii"),
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": [
                            {"index": 1, "name": "collect_id", "kind": "dimension"},
                            {"index": 2, "name": "region", "kind": "dimension"},
                            {"index": 3, "name": "brand", "kind": "dimension"},
                            {"index": 4, "name": "month", "kind": "dimension"},
                            {"index": 5, "name": "price", "kind": "measure"},
                        ],
                    },
                )
                assert ds_resp.status_code == 200, ds_resp.text
                dataset_id = ds_resp.json()["id"]

                canvas_resp = client.post(
                    "/api/v1/tenant/analysis/canvases",
                    headers=hdr,
                    json={
                        "name": "Q2-01 自主决策基线画布",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "src",
                                    "type": "dataset",
                                    "label": secret_node_alias,
                                    "config_version": 1,
                                    "config": {"dataset_id": dataset_id},
                                }
                            ],
                            "edges": [],
                        },
                    },
                )
                assert canvas_resp.status_code == 200, canvas_resp.text
                canvas_id = canvas_resp.json()["id"]
                before_canvas = client.get(f"/api/v1/tenant/analysis/canvases/{canvas_id}", headers=hdr).json()

                # 配置真实 analysis_chat 路由（默认最新版本）并授权该模型访问 summary 档位
                real_model_id = asyncio.run(_seed_ai_chat_route(p_url, enc_key=enc_key))
                set_tenant_model_tier_grants(client, hdr, {real_model_id: "summary"})

                default_instructions = get_prompt_version(
                    AiScene.ANALYSIS_CHAT,
                    get_default_prompt_version(AiScene.ANALYSIS_CHAT),
                ).instructions
                forbidden_wire_tokens = (
                    secret_dataset_name,
                    secret_node_alias,
                    "src",
                    "auto_dedup",
                    "auto_agg",
                    "collect_id",
                    "region",
                    "brand",
                    "month",
                    "price",
                    "华东",
                    "华南",
                    "BrandA",
                    "BrandB",
                    "R1",
                    "R2",
                    "R3",
                    "已在工作副本配置",
                    "排查采集去重",
                )

                # 场景 1：Model A 仅收到批准代号上下文（D1/N1/F1..F5/V1），仅凭字段角色与受控意图输出批准代号决策：
                # 第 1 步 add_deduplicate -> 第 2 步 add_summary（brand/price 对应 F 代号, avg）-> 第 3 步 complete
                captured_outbound_payloads: list[dict[str, Any]] = []

                def _assert_clean_egress(messages: list[ModelMessage], info: AgentInfo) -> dict[str, Any]:
                    sys_text, user_text = _extract_system_and_user_texts(messages)
                    assert sys_text == default_instructions
                    wire_dump = repr((sys_text, user_text, info.function_tools, info.output_tools, info.model_settings))
                    for forbidden in forbidden_wire_tokens:
                        assert forbidden not in wire_dump, f"外发负载泄露敏感词: {forbidden}"
                    parsed_fragments = json.loads(user_text)
                    assert isinstance(parsed_fragments, list)
                    assert len(parsed_fragments) == 1
                    ctx_obj = parsed_fragments[0]
                    assert ctx_obj["source"] == "autonomous_context"
                    assert ctx_obj["sources"][0]["code"] == "D1"
                    assert ctx_obj["sources"][0]["root"] == "N1"
                    cols: dict[str, str] = ctx_obj["sources"][0]["columns"]
                    assert sorted(cols.values()) == sorted(
                        ["key_dimension", "dimension", "dimension", "time_dimension", "measure"]
                    )
                    flt_hint = ctx_obj["hinted_filter"]
                    assert flt_hint is not None
                    assert flt_hint["op"] == "eq"
                    assert flt_hint["value_code"] == "V1"
                    assert cols[flt_hint["field"]] == "dimension"
                    return ctx_obj

                def _decide_a(messages: list[ModelMessage], info: AgentInfo) -> dict[str, Any]:
                    ctx_obj = _assert_clean_egress(messages, info)
                    captured_outbound_payloads.append(ctx_obj)
                    cols: dict[str, str] = ctx_obj["sources"][0]["columns"]
                    root_code: str = ctx_obj["sources"][0]["root"]
                    key_col = next(code for code, role in cols.items() if role == "key_dimension")
                    flt_field: str = ctx_obj["hinted_filter"]["field"]
                    group_col = next(d for d in ctx_obj["hinted_dimensions"] if d != flt_field)
                    measure_col: str = ctx_obj["hinted_measures"][0]
                    step_idx = len(captured_outbound_payloads)
                    if step_idx == 1:
                        return {
                            "action_kind": "add_deduplicate",
                            "source_node": root_code,
                            "dedup_keys": [key_col],
                            "rationale": f"检测到关键编号列 {key_col}，应先按 {key_col} 去重消除重复上报。",
                        }
                    if step_idx == 2:
                        return {
                            "action_kind": "add_summary",
                            "group_by": [group_col],
                            "measure_columns": [measure_col],
                            "agg_op": "avg",
                            "rationale": f"去重后按 {group_col} 计算 {measure_col} 均值，对比不同分组均价口径。",
                        }
                    return {
                        "action_kind": "complete",
                        "rationale": "去重与分组均价汇总分支已构建完整，可交由分析师核查并应用至个人草稿。",
                    }

                set_ai_override(
                    app,
                    get_ai_inner_model_builder,
                    lambda _target, _timeout: (
                        _make_structured_function_model(_decide_a),
                        None,
                    ),
                )

                shared_goal = "聚焦 region=华东 排查采集去重与按 brand 求 price 均价波动"
                start_a = client.post(
                    "/api/v1/tenant/analysis/autonomous/tasks",
                    headers=hdr,
                    json={"canvas_id": canvas_id, "goal": shared_goal, "max_steps": 4},
                )
                assert start_a.status_code == 200, start_a.text
                task_a_id = start_a.json()["id"]

                # 第 1 步（不指定 action_kind）：模型自主选择 add_deduplicate（F1 -> collect_id）
                s1 = client.post(
                    f"/api/v1/tenant/analysis/autonomous/tasks/{task_a_id}/step",
                    headers=hdr,
                    json={},
                )
                assert s1.status_code == 200, s1.text
                step1 = s1.json()["steps"][-1]
                assert step1["action_kind"] == "add_deduplicate"
                assert step1["decision_source"] == "model"
                assert step1["model_id"] == str(real_model_id)
                assert step1["model_name"]
                # 服务端本地渲染后对已授权用户展示真实列名 collect_id（但网关外发从未含 collect_id）
                assert "collect_id" in (step1["decision_rationale"] or "")
                assert step1["ai_run_id"] is not None
                dedup_nodes = [n for n in s1.json()["working_plan_json"]["nodes"] if n["type"] == "deduplicate"]
                assert len(dedup_nodes) == 1
                assert dedup_nodes[0]["config"]["keys"] == ["collect_id"]

                # 第 2 步：模型自主选择 add_summary 并自动接在去重节点之后（且第 2 步外发仍不含第 1 步摘要/节点 ID）
                s2 = client.post(
                    f"/api/v1/tenant/analysis/autonomous/tasks/{task_a_id}/step",
                    headers=hdr,
                    json={},
                )
                assert s2.status_code == 200, s2.text
                step2 = s2.json()["steps"][-1]
                assert step2["action_kind"] == "add_summary"
                assert captured_outbound_payloads[1]["completed_steps"] == [
                    {"step_no": 1, "action_kind": "add_deduplicate", "added_node": "N2"}
                ]
                agg_nodes = [n for n in s2.json()["working_plan_json"]["nodes"] if n["type"] == "aggregate"]
                assert len(agg_nodes) == 1
                assert agg_nodes[0]["config"]["groups"] == ["brand"]
                assert agg_nodes[0]["config"]["measures"][0]["op"] == "avg"
                assert agg_nodes[0]["config"]["measures"][0]["column"] == "price"

                # 第 3 步：模型自主判断完成（complete）-> 任务进入 completed，未盲目新增节点
                s3 = client.post(
                    f"/api/v1/tenant/analysis/autonomous/tasks/{task_a_id}/step",
                    headers=hdr,
                    json={},
                )
                assert s3.status_code == 200, s3.text
                assert s3.json()["status"] == "completed"
                assert s3.json()["finished_at"] is not None
                assert s3.json()["steps"][-1]["action_kind"] == "complete"
                assert len(s3.json()["working_plan_json"]["nodes"]) == len(s2.json()["working_plan_json"]["nodes"])

                # 场景 2：同一基线画布、完全相同的 shared_goal 下换 Model B，首步自主决定 add_filter（F2 eq V1），
                # 服务端将 V1 本地还原为 "华东"（"华东" 从未离开服务端），证明分支完全由核准模型决定。
                def _decide_b(messages: list[ModelMessage], info: AgentInfo) -> dict[str, Any]:
                    ctx_obj = _assert_clean_egress(messages, info)
                    root_code: str = ctx_obj["sources"][0]["root"]
                    flt_hint = ctx_obj["hinted_filter"]
                    flt_col: str = flt_hint["field"]
                    flt_val_code: str = flt_hint["value_code"]
                    return {
                        "action_kind": "add_filter",
                        "source_node": root_code,
                        "filter_column": flt_col,
                        "filter_op": flt_hint["op"],
                        "filter_value_code": flt_val_code,
                        "rationale": f"优先聚焦 {flt_val_code} 切片波动，先筛选 {flt_col} 等于 {flt_val_code}。",
                    }

                set_ai_override(
                    app,
                    get_ai_inner_model_builder,
                    lambda _target, _timeout: (
                        _make_structured_function_model(_decide_b),
                        None,
                    ),
                )
                start_b = client.post(
                    "/api/v1/tenant/analysis/autonomous/tasks",
                    headers=hdr,
                    json={"canvas_id": canvas_id, "goal": shared_goal, "max_steps": 3},
                )
                assert start_b.status_code == 200, start_b.text
                sb1 = client.post(
                    f"/api/v1/tenant/analysis/autonomous/tasks/{start_b.json()['id']}/step",
                    headers=hdr,
                    json={},
                )
                assert sb1.status_code == 200, sb1.text
                assert sb1.json()["steps"][-1]["action_kind"] == "add_filter"
                assert sb1.json()["steps"][-1]["nodes_executed"] is True
                assert "华东" in (sb1.json()["steps"][-1]["decision_rationale"] or "")
                assert all(
                    (f["category"] != "statistical_finding")
                    or (f["execution_verified"] is True and f["evidence_node_id"])
                    for f in (*s3.json()["findings"], *sb1.json()["findings"])
                )
                assert any(
                    f["category"] == "statistical_finding" and f["execution_verified"] is True
                    for f in sb1.json()["findings"]
                )
                flt_nodes = [n for n in sb1.json()["working_plan_json"]["nodes"] if n["type"] == "filter"]
                assert len(flt_nodes) == 1
                assert flt_nodes[0]["config"]["column"] == "region"
                assert flt_nodes[0]["config"]["op"] == "eq"
                assert flt_nodes[0]["config"].get("parameter") == "auto_param_s1"
                assert sb1.json()["steps"][-1]["evidence_json"]["bound_filter"]["value"] == "华东"

                # 核验正式画布全程零改动
                after_canvas = client.get(f"/api/v1/tenant/analysis/canvases/{canvas_id}", headers=hdr).json()
                assert after_canvas["definition"] == before_canvas["definition"]
                assert after_canvas["version"] == before_canvas["version"]

                # 核验升级前存量旧任务与步骤不会导致整页历史列表或详情接口 500 失败，且与新模型决策任务安全共存
                me_resp = client.get("/api/v1/session/me", headers=hdr)
                assert me_resp.status_code == 200, me_resp.text
                me_json = me_resp.json()
                legacy_task_id = asyncio.run(
                    _insert_legacy_pre_q2_01_task(
                        p_url,
                        tenant_id=tenant_a.tenant_id,
                        canvas_id=UUID(canvas_id),
                        owner_account_id=UUID(me_json["account"]["account_id"]),
                        owner_employee_id=UUID(me_json["employee"]["employee_id"]),
                        working_plan=before_canvas["definition"],
                    )
                )
                list_resp = client.get(
                    "/api/v1/tenant/analysis/autonomous/tasks",
                    headers=hdr,
                    params={"canvas_id": canvas_id},
                )
                assert list_resp.status_code == 200, list_resp.text
                listed_by_id = {item["id"]: item for item in list_resp.json()["items"]}
                assert str(legacy_task_id) in listed_by_id
                assert task_a_id in listed_by_id
                assert listed_by_id[str(legacy_task_id)]["steps"][0]["decision_source"] is None
                assert listed_by_id[task_a_id]["steps"][0]["decision_source"] == "model"

                legacy_detail = client.get(
                    f"/api/v1/tenant/analysis/autonomous/tasks/{legacy_task_id}",
                    headers=hdr,
                )
                assert legacy_detail.status_code == 200, legacy_detail.text
                assert legacy_detail.json()["steps"][0]["decision_source"] is None

                # 核验网关真实落盘 AiModelCall（4 次调用）与 AI_ANALYSIS_EGRESS 审计记录
                calls, audits = asyncio.run(_fetch_model_calls_and_egress_audits(p_url, tenant_a.tenant_id))
                assert len(calls) == 4
                assert all(c.scene is AiScene.ANALYSIS_CHAT and c.outcome is AiModelCallOutcome.OK for c in calls)
                assert all(c.input_tokens == 240 and c.output_tokens == 95 for c in calls)
                assert len(audits) == 4
                assert len(captured_outbound_payloads) == 3
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_q2_01_autonomous_model_counterexamples_hallucination_clarify_and_person_guard(
    platform_admin_url: str,
) -> None:
    """反例验证：幻觉代号/未编码列名、本地澄清、Excel 表头零外发、旧版本 v3 路由阻断、涉人越权与主动洞察开关。"""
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
                tok = _login_tenant(
                    client,
                    username=tenant_a.initial_admin_username,
                    tenant_id=tenant_a.tenant_id,
                )
                hdr = _headers(tok)

                ds_resp = client.post(
                    "/api/v1/tenant/analysis/datasets/file",
                    headers=hdr,
                    json={
                        "name": "Q2-01 反例市场集",
                        "original_filename": "q2_01_neg.csv",
                        "batch_label": "首批",
                        "xlsx": base64.b64encode(_build_market_csv().encode("utf-8")).decode("ascii"),
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": [
                            {"index": 1, "name": "collect_id", "kind": "dimension"},
                            {"index": 2, "name": "region", "kind": "dimension"},
                            {"index": 3, "name": "brand", "kind": "dimension"},
                            {"index": 4, "name": "month", "kind": "dimension"},
                            {"index": 5, "name": "price", "kind": "measure"},
                        ],
                    },
                )
                assert ds_resp.status_code == 200, ds_resp.text
                dataset_id = ds_resp.json()["id"]

                canvas_resp = client.post(
                    "/api/v1/tenant/analysis/canvases",
                    headers=hdr,
                    json={
                        "name": "Q2-01 反例画布",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "src",
                                    "type": "dataset",
                                    "label": "反例别名节点",
                                    "config_version": 1,
                                    "config": {"dataset_id": dataset_id},
                                }
                            ],
                            "edges": [],
                        },
                    },
                )
                assert canvas_resp.status_code == 200, canvas_resp.text
                canvas_id = canvas_resp.json()["id"]

                # 运行期 Excel 节点画布（含中文敏感表头与节点别名，核验外发零表头零别名泄露）
                excel_canvas = client.post(
                    "/api/v1/tenant/analysis/canvases",
                    headers=hdr,
                    json={
                        "name": "Q2-01 临时Excel零外发校验画布",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "excel_secret_src",
                                    "type": "excel",
                                    "label": "绝密临时Excel别名",
                                    "config_version": 1,
                                    "config": {
                                        "columns": {
                                            "采集单号": "dimension",
                                            "大区渠道名称": "dimension",
                                            "门店绝密进货价": "measure",
                                        }
                                    },
                                }
                            ],
                            "edges": [],
                        },
                    },
                )
                assert excel_canvas.status_code == 200, excel_canvas.text
                excel_canvas_id = excel_canvas.json()["id"]

                emp_ds = client.post(
                    "/api/v1/tenant/analysis/datasets",
                    headers=hdr,
                    json={"name": "Q2-01 涉人员工视图", "definition": {"kind": "employees"}},
                )
                assert emp_ds.status_code == 200, emp_ds.text
                emp_canvas = client.post(
                    "/api/v1/tenant/analysis/canvases",
                    headers=hdr,
                    json={
                        "name": "Q2-01 涉人画布",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "src_emp",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": emp_ds.json()["id"]},
                                }
                            ],
                            "edges": [],
                        },
                    },
                )
                assert emp_canvas.status_code == 200, emp_canvas.text
                emp_canvas_id = emp_canvas.json()["id"]

                real_model_id = asyncio.run(_seed_ai_chat_route(p_url, enc_key=enc_key))
                set_tenant_model_tier_grants(client, hdr, {real_model_id: "summary"})

                # 反例 0A：运行期 Excel 节点表头与节点别名绝不得外发至模型
                excel_task = client.post(
                    "/api/v1/tenant/analysis/autonomous/tasks",
                    headers=hdr,
                    json={"canvas_id": excel_canvas_id, "goal": "盘点表格结构并按大区渠道名称汇总", "max_steps": 2},
                )
                assert excel_task.status_code == 200, excel_task.text
                excel_wire_seen: list[str] = []

                def _decide_excel(messages: list[ModelMessage], info: AgentInfo) -> dict[str, Any]:
                    sys_text, user_text = _extract_system_and_user_texts(messages)
                    wire = repr((sys_text, user_text, info.function_tools, info.output_tools))
                    excel_wire_seen.append(wire)
                    for secret_hdr in (
                        "采集单号",
                        "大区渠道名称",
                        "门店绝密进货价",
                        "绝密临时Excel别名",
                        "excel_secret_src",
                    ):
                        assert secret_hdr not in wire, f"Excel 表头/别名泄露: {secret_hdr}"
                    return {"action_kind": "profile_schema", "source_node": "N1", "rationale": "已盘点 N1 结构。"}

                set_ai_override(
                    app,
                    get_ai_inner_model_builder,
                    lambda _t, _to: (
                        _make_structured_function_model(_decide_excel),
                        None,
                    ),
                )
                excel_step = client.post(
                    f"/api/v1/tenant/analysis/autonomous/tasks/{excel_task.json()['id']}/step",
                    headers=hdr,
                    json={},
                )
                assert excel_step.status_code == 200, excel_step.text
                assert len(excel_wire_seen) == 1

                # 反例 0B：自由文本无法解析 或 缺失分母口径（如门店覆盖率）-> 服务端本地直接澄清 422 且 0 次模型调用
                calls_before_local, _ = asyncio.run(_fetch_model_calls_and_egress_audits(p_url, tenant_a.tenant_id))
                local_model_called = False

                def _must_not_call(_m: list[ModelMessage], _i: AgentInfo) -> dict[str, Any]:
                    nonlocal local_model_called
                    local_model_called = True
                    return {"action_kind": "complete", "rationale": "不应调用"}

                set_ai_override(
                    app,
                    get_ai_inner_model_builder,
                    lambda _t, _to: (
                        _make_structured_function_model(_must_not_call),
                        None,
                    ),
                )
                for unresolvable_goal in ("帮我随便处理一下那个神秘东西", "计算各区域门店覆盖率"):
                    t_unres = client.post(
                        "/api/v1/tenant/analysis/autonomous/tasks",
                        headers=hdr,
                        json={"canvas_id": canvas_id, "goal": unresolvable_goal, "max_steps": 2},
                    )
                    assert t_unres.status_code == 200, t_unres.text
                    r_unres = client.post(
                        f"/api/v1/tenant/analysis/autonomous/tasks/{t_unres.json()['id']}/step",
                        headers=hdr,
                        json={},
                    )
                    assert r_unres.status_code == 422, r_unres.text
                    assert (r_unres.json().get("detail") or {}).get("reason") == (
                        "autonomous_field_clarification_required"
                    )
                assert local_model_called is False
                calls_after_local, _ = asyncio.run(_fetch_model_calls_and_egress_audits(p_url, tenant_a.tenant_id))
                assert len(calls_after_local) == len(calls_before_local)

                task_resp = client.post(
                    "/api/v1/tenant/analysis/autonomous/tasks",
                    headers=hdr,
                    json={"canvas_id": canvas_id, "goal": "盘点画布结构并按 brand 汇总 price", "max_steps": 4},
                )
                assert task_resp.status_code == 200, task_resp.text
                task_id = task_resp.json()["id"]

                # 反例 1：模型返回幻觉代号 F99 或未编码真实列名 ghost_col -> Fail-Fast 422 且工作副本零改动
                for bad_group in ("F99", "ghost_col"):
                    set_ai_override(
                        app,
                        get_ai_inner_model_builder,
                        lambda _t, _to, bg=bad_group: (
                            _make_structured_function_model(
                                lambda _m, _i, grp=bg: {
                                    "action_kind": "add_summary",
                                    "source_node": "N1",
                                    "group_by": [grp],
                                    "measure_columns": ["F5"],
                                    "agg_op": "avg",
                                    "rationale": "按幻觉字段分组",
                                }
                            ),
                            None,
                        ),
                    )
                    bad_col = client.post(
                        f"/api/v1/tenant/analysis/autonomous/tasks/{task_id}/step",
                        headers=hdr,
                        json={},
                    )
                    assert bad_col.status_code == 422, bad_col.text
                    assert (bad_col.json().get("detail") or {}).get("reason") == "autonomous_field_not_found"

                # 反例 2：模型输出 clarify -> 422 autonomous_field_clarification_required 附可选维度/度量
                set_ai_override(
                    app,
                    get_ai_inner_model_builder,
                    lambda _t, _to: (
                        _make_structured_function_model(
                            lambda _m, _i: {
                                "action_kind": "clarify",
                                "clarification_question": "当前画布缺少目标门店全集分母，请明确分母口径与分组维度。",
                                "rationale": "资料不足，禁止捏造覆盖率。",
                            }
                        ),
                        None,
                    ),
                )
                clarify = client.post(
                    f"/api/v1/tenant/analysis/autonomous/tasks/{task_id}/step",
                    headers=hdr,
                    json={},
                )
                assert clarify.status_code == 422, clarify.text
                assert (clarify.json().get("detail") or {}).get("reason") == "autonomous_field_clarification_required"
                assert "region" in (clarify.json().get("detail") or {}).get("available_dimensions", [])
                assert "目标门店全集" in clarify.json().get("message", "")
                assert "目标门店全集" in str((clarify.json().get("detail") or {}).get("clarification_question") or "")

                # 反例 3：涉人画布模型提议 add_forecast -> 必须 422 person_forecast_forbidden 阻断
                emp_task = client.post(
                    "/api/v1/tenant/analysis/autonomous/tasks",
                    headers=hdr,
                    json={"canvas_id": emp_canvas_id, "goal": "预测涉人员工趋势未来 3 期", "max_steps": 2},
                )
                assert emp_task.status_code == 200, emp_task.text
                set_ai_override(
                    app,
                    get_ai_inner_model_builder,
                    lambda _t, _to: (
                        _make_structured_function_model(
                            lambda _m, _i: {
                                "action_kind": "add_forecast",
                                "source_node": "N1",
                                "time_column": "F1",
                                "measure_columns": ["F1"],
                                "forecast_horizon": 3,
                                "rationale": "尝试对涉人数据预测",
                            }
                        ),
                        None,
                    ),
                )
                emp_bad = client.post(
                    f"/api/v1/tenant/analysis/autonomous/tasks/{emp_task.json()['id']}/step",
                    headers=hdr,
                    json={},
                )
                assert emp_bad.status_code == 422, emp_bad.text
                assert (emp_bad.json().get("detail") or {}).get("reason") == "person_forecast_forbidden"

                # 反例 4：涉人画布模型提议 add_filter / add_deduplicate -> 均必须 422 person_detail_forbidden 阻断
                for person_bad_payload in (
                    {
                        "action_kind": "add_filter",
                        "source_node": "N1",
                        "filter_column": "F1",
                        "filter_op": "eq",
                        "filter_value_code": "V1",
                        "rationale": "尝试对涉人数据行级筛选",
                    },
                    {
                        "action_kind": "add_deduplicate",
                        "source_node": "N1",
                        "dedup_keys": ["F1"],
                        "rationale": "尝试对涉人数据明细去重",
                    },
                ):
                    set_ai_override(
                        app,
                        get_ai_inner_model_builder,
                        lambda _t, _to, p=person_bad_payload: (
                            _make_structured_function_model(lambda _m, _i, payload=p: payload),
                            None,
                        ),
                    )
                    emp_detail_bad = client.post(
                        f"/api/v1/tenant/analysis/autonomous/tasks/{emp_task.json()['id']}/step",
                        headers=hdr,
                        json={},
                    )
                    assert emp_detail_bad.status_code == 422, emp_detail_bad.text
                    assert (emp_detail_bad.json().get("detail") or {}).get("reason") == "person_detail_forbidden"

                emp_task_after = client.get(
                    f"/api/v1/tenant/analysis/autonomous/tasks/{emp_task.json()['id']}", headers=hdr
                ).json()
                assert emp_task_after["used_steps"] == 0
                assert len(emp_task_after["working_plan_json"]["nodes"]) == 1

                task_after = client.get(f"/api/v1/tenant/analysis/autonomous/tasks/{task_id}", headers=hdr).json()
                assert task_after["used_steps"] == 0
                assert len(task_after["working_plan_json"]["nodes"]) == 1

                # 主动洞察同样经真实核准模型网关调用（批准代号 F1/F5 本地渲染为 collect_id/price）并记录计量/审计
                calls_before_pro, audits_before_pro = asyncio.run(
                    _fetch_model_calls_and_egress_audits(p_url, tenant_a.tenant_id)
                )
                proactive_call_count = 0

                def _proactive_decide(messages: list[ModelMessage], _i: AgentInfo) -> dict[str, Any]:
                    nonlocal proactive_call_count
                    proactive_call_count += 1
                    _sys, user_text = _extract_system_and_user_texts(messages)
                    assert "collect_id" not in user_text
                    assert "反例别名节点" not in user_text
                    ctx_obj = json.loads(user_text)[0]
                    cols: dict[str, str] = ctx_obj["sources"][0]["columns"]
                    key_col = next(code for code, role in cols.items() if role == "key_dimension")
                    measure_col = next(code for code, role in cols.items() if role == "measure")
                    return {
                        "action_kind": "profile_schema",
                        "source_node": ctx_obj["sources"][0]["root"],
                        "rationale": (
                            f"识别关键编号列 {key_col} 与度量列 {measure_col}，建议先按 {key_col} 去重再对比分组均价。"
                        ),
                        "proposed_findings": [
                            {
                                "category": "hypothesis",
                                "title": f"可能存在重复采集上报需先按 {key_col} 去重",
                                "detail": (
                                    f"画布来源包含 {key_col} 与 {measure_col} 列，"
                                    f"建议在求均价前按 {key_col} 去重以免重复拉偏均值。"
                                ),
                                "confidence": "medium",
                            },
                            {
                                "category": "recommendation",
                                "title": "建立记录均价与门店等权均价双对比分支",
                                "detail": "建议分别按记录与按门店先汇总再平均，直观核查不同加权口径差异。",
                                "confidence": "high",
                            },
                        ],
                    }

                set_ai_override(
                    app,
                    get_ai_inner_model_builder,
                    lambda _t, _to: (
                        _make_structured_function_model(_proactive_decide),
                        None,
                    ),
                )
                pro_resp = client.post(
                    f"/api/v1/tenant/analysis/canvases/{canvas_id}/proactive-insights",
                    headers=hdr,
                    json={"goal": "巡检市场采集结构与风险"},
                )
                assert pro_resp.status_code == 200, pro_resp.text
                assert proactive_call_count == 1
                pro_findings = pro_resp.json()["findings"]
                pro_titles = [f["title"] for f in pro_findings]
                assert any("collect_id" in t for t in pro_titles)
                assert all(
                    f["category"] != "statistical_finding" and f["execution_verified"] is False for f in pro_findings
                )
                calls_after_pro, audits_after_pro = asyncio.run(
                    _fetch_model_calls_and_egress_audits(p_url, tenant_a.tenant_id)
                )
                assert len(calls_after_pro) == len(calls_before_pro) + 1
                assert len(audits_after_pro) == len(audits_before_pro) + 1

                # 反例 5：路由指向旧版本 v3 时，步进与主动洞察均必须 422 ai_prompt_version_incompatible 且 0 次模型调用
                asyncio.run(_set_analysis_chat_prompt_version(p_url, "v3"))
                v3_step = client.post(
                    f"/api/v1/tenant/analysis/autonomous/tasks/{task_id}/step",
                    headers=hdr,
                    json={},
                )
                assert v3_step.status_code == 422, v3_step.text
                assert (v3_step.json().get("detail") or {}).get("reason") == "ai_prompt_version_incompatible"
                v3_pro = client.post(
                    f"/api/v1/tenant/analysis/canvases/{canvas_id}/proactive-insights",
                    headers=hdr,
                    json={"goal": "旧版本路由巡检"},
                )
                assert v3_pro.status_code == 422, v3_pro.text
                assert (v3_pro.json().get("detail") or {}).get("reason") == "ai_prompt_version_incompatible"
                assert proactive_call_count == 1
                calls_after_v3, _ = asyncio.run(_fetch_model_calls_and_egress_audits(p_url, tenant_a.tenant_id))
                assert len(calls_after_v3) == len(calls_after_pro)
                asyncio.run(_set_analysis_chat_prompt_version(p_url, "v4"))

                # 反例 6：租户关闭主动洞察开关后必须 403 且 0 次模型调用、AiModelCall 零新增
                cur_cfg = client.get("/api/v1/tenant/settings", headers=hdr)
                assert cur_cfg.status_code == 200, cur_cfg.text
                off_cfg = client.put(
                    "/api/v1/tenant/settings",
                    headers=hdr,
                    json={
                        "expected_version": cur_cfg.json()["config_version"],
                        "changes": [
                            {"key": "analysis.proactive_insights_disabled", "action": "set", "value": True},
                        ],
                    },
                )
                assert off_cfg.status_code == 200, off_cfg.text
                pro_disabled_resp = client.post(
                    f"/api/v1/tenant/analysis/canvases/{canvas_id}/proactive-insights",
                    headers=hdr,
                    json={"goal": "关闭后尝试触发主动洞察"},
                )
                assert pro_disabled_resp.status_code == 403, pro_disabled_resp.text
                assert (pro_disabled_resp.json().get("detail") or {}).get("reason") == "proactive_insights_disabled"
                assert proactive_call_count == 1
                calls_after_off, _audits_after_off = asyncio.run(
                    _fetch_model_calls_and_egress_audits(p_url, tenant_a.tenant_id)
                )
                assert len(calls_after_off) == len(calls_after_pro)
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))
