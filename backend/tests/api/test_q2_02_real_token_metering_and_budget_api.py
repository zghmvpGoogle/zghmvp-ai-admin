"""Q2-02（#377）TDD 验收测试：自主探索与主动洞察真实 Token 计量、单价费用核算与三重预算门禁。

严格使用真实 PG18 + FastAPI TestClient + app.state.ai_inner_model_builder 注入 FunctionModel，
验证网关真实 `RequestUsage` 计量、按平台 `AiModel` 单价核算 CNY 成本、任务预算/租户上限/平台月度额度三重门禁、
真实超额穿透锁定 `budget_exhausted`、租户自有密钥跳过平台月度扣减、撤销不退还预算与预算看板真实/历史区分。
"""

from __future__ import annotations

import asyncio
import base64
import json
import secrets
from decimal import Decimal
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from fastapi.testclient import TestClient
from pydantic import SecretStr
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.usage import RequestUsage

from app.ai.providers import build_provider_key_aad
from app.core.ai_deps import get_ai_inner_model_builder
from app.core.secret_box import SecretBox, generate_encryption_key
from app.core.settings import AppEnv, Settings
from app.db.ai_enums import AiKeySource, AiModelCallOutcome, AiProviderCode, AiQuotaReservationStatus, AiScene
from app.db.platform.ai import AiQuotaMonth, AiQuotaReservation
from app.db.platform.plans import Plan
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.tenant.ai import AiModelCall, AiTenantKey, AiTenantSceneRoute
from app.main import create_app
from app.tenancy import TenantEnginePool, dispose_all_tenant_engines, open_tenant_session
from tests.ai_overrides import set_ai_override
from tests.api.test_ai_chat_confirmations_and_retention_api import _seed_ai_chat_route
from tests.api.test_analysis_chat import set_tenant_model_tier_grants
from tests.api.test_q2_01_autonomous_model_decision_api import (
    _build_market_csv,
    _headers,
    _insert_legacy_pre_q2_01_task,
    _login_tenant,
)
from tests.conftest import TEST_STORAGE_ROOT, temporary_platform_database
from tests.fixtures.permission_matrix_sample import build_golden_sample, cleanup_golden_sample


def _make_usage_function_model(
    usages_and_decisions: list[tuple[int, int, dict[str, Any]]],
    *,
    call_counter: list[int],
) -> FunctionModel:
    queue = iter(usages_and_decisions)

    def _responder(_messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        call_counter.append(1)
        in_tok, out_tok, payload = next(queue)
        output_tools = list(info.output_tools or ())
        if output_tools:
            return ModelResponse(
                parts=[ToolCallPart(tool_name=output_tools[0].name, args=payload, tool_call_id="call_q2_02")],
                usage=RequestUsage(input_tokens=in_tok, output_tokens=out_tok),
            )
        return ModelResponse(
            parts=[TextPart(json.dumps(payload, ensure_ascii=False))],
            usage=RequestUsage(input_tokens=in_tok, output_tokens=out_tok),
        )

    return FunctionModel(_responder)


async def _set_platform_monthly_quota(platform_url: str, quota_tokens: int) -> None:
    engine = create_platform_engine(platform_url)
    factory = create_platform_session_factory(engine)
    try:
        async with factory() as ps, ps.begin():
            await ps.execute(sa.update(Plan).values(ai_monthly_token_quota=quota_tokens))
    finally:
        await engine.dispose()


async def _fetch_quota_and_calls(
    platform_url: str,
    tenant_id: UUID,
) -> tuple[list[AiQuotaMonth], list[AiQuotaReservation], list[AiModelCall]]:
    engine = create_platform_engine(platform_url)
    factory = create_platform_session_factory(engine)
    pool = TenantEnginePool()
    try:
        async with (
            factory() as ps,
            open_tenant_session(tenant_id, platform_session=ps, engine_pool=pool) as ts,
        ):
            months = list((await ps.scalars(sa.select(AiQuotaMonth).where(AiQuotaMonth.tenant_id == tenant_id))).all())
            reservations = list(
                (await ps.scalars(sa.select(AiQuotaReservation).where(AiQuotaReservation.tenant_id == tenant_id))).all()
            )
            calls = list((await ts.scalars(sa.select(AiModelCall).order_by(AiModelCall.id.asc()))).all())
            return months, reservations, calls
    finally:
        await pool.dispose_all()
        await engine.dispose()


async def _configure_tenant_byok_route(
    platform_url: str,
    *,
    tenant_id: UUID,
    model_id: UUID,
    enc_key: str,
    actor_employee_id: UUID,
) -> None:
    """为租户配置 analysis_chat 的自有密钥覆盖路由（key_source=TENANT，v4）。"""
    engine = create_platform_engine(platform_url)
    factory = create_platform_session_factory(engine)
    pool = TenantEnginePool()
    box = SecretBox(enc_key)
    try:
        async with (
            factory() as ps,
            open_tenant_session(tenant_id, platform_session=ps, engine_pool=pool) as ts,
        ):
            ts.add(
                AiTenantKey(
                    provider_code=AiProviderCode.DEEPSEEK,
                    api_key_ciphertext=box.encrypt(
                        "sk-tenant-byok-q2-02-9876",
                        aad=build_provider_key_aad(AiProviderCode.DEEPSEEK, tenant_id=tenant_id),
                    ),
                    key_last4="9876",
                    version=1,
                    updated_by_employee_id=actor_employee_id,
                )
            )
            ts.add(
                AiTenantSceneRoute(
                    scene=AiScene.ANALYSIS_CHAT,
                    key_source=AiKeySource.TENANT,
                    primary_model_id=model_id,
                    backup_model_id=None,
                    prompt_version="v4",
                    version=1,
                    updated_by_employee_id=actor_employee_id,
                )
            )
            await ts.commit()
    finally:
        await pool.dispose_all()
        await engine.dispose()


def _create_market_canvas(client: TestClient, hdr: dict[str, str]) -> tuple[str, dict[str, Any]]:
    ds_resp = client.post(
        "/api/v1/tenant/analysis/datasets/file",
        headers=hdr,
        json={
            "name": "Q2-02 真实计量市场采价表",
            "original_filename": "q2_02_market.csv",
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
            "name": "Q2-02 真实预算验收画布",
            "definition": {
                "schema_version": 2,
                "nodes": [
                    {
                        "id": "src",
                        "type": "dataset",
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
    return canvas_id, before_canvas


def test_q2_02_real_token_metering_overshoot_lock_undo_non_refundable_and_budget_distinction(
    platform_admin_url: str,
) -> None:
    """验收反例 1、反例 2、撤销不退还与预算看板区分真实计量与历史估算任务。"""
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
                canvas_id, before_canvas = _create_market_canvas(client, hdr)
                # _seed_ai_chat_route 定价：input_price_per_million=2.0 CNY, output_price_per_million=8.0 CNY
                real_model_id = asyncio.run(_seed_ai_chat_route(p_url, enc_key=enc_key))
                set_tenant_model_tier_grants(client, hdr, {real_model_id: "summary"})

                # --- 反例 1：真实 RequestUsage(320, 180) -> 记账 500 Token、0.002080 CNY、tokens_is_estimated=False ---
                calls_1: list[int] = []
                set_ai_override(
                    app,
                    get_ai_inner_model_builder,
                    lambda _t, _to: (
                        _make_usage_function_model(
                            [
                                (
                                    320,
                                    180,
                                    {
                                        "action_kind": "profile_schema",
                                        "source_node": "N1",
                                        "rationale": "完成结构盘点以核验真实计量。",
                                    },
                                )
                            ],
                            call_counter=calls_1,
                        ),
                        None,
                    ),
                )
                t1 = client.post(
                    "/api/v1/tenant/analysis/autonomous/tasks",
                    headers=hdr,
                    json={"canvas_id": canvas_id, "goal": "盘点市场采价结构", "max_steps": 4, "token_budget": 2000},
                )
                assert t1.status_code == 200, t1.text
                t1_id = t1.json()["id"]
                s1 = client.post(
                    f"/api/v1/tenant/analysis/autonomous/tasks/{t1_id}/step",
                    headers=hdr,
                    json={},
                )
                assert s1.status_code == 200, s1.text
                s1_body = s1.json()
                assert s1_body["used_tokens"] == 500
                assert s1_body["remaining_tokens"] == 1500
                assert s1_body["tokens_is_estimated"] is False
                assert s1_body["estimated_cost_micro_usd"] == 0
                # (320 * 2.0 + 180 * 8.0) / 1_000_000 = 2080 / 1_000_000 = 0.002080 CNY
                assert Decimal(str(s1_body["actual_cost_cny"])) == Decimal("0.002080")
                step1 = s1_body["steps"][-1]
                assert step1["tokens_used"] == 500
                assert step1["input_tokens"] == 320
                assert step1["output_tokens"] == 180
                assert Decimal(str(step1["actual_cost_cny"])) == Decimal("0.002080")
                assert step1["tokens_is_estimated"] is False

                # 核验网关台账与平台月度预留结算（零悬挂 RESERVED）
                months, reservations, calls = asyncio.run(_fetch_quota_and_calls(p_url, tenant_a.tenant_id))
                assert len(calls) == 1
                assert calls[0].input_tokens == 320
                assert calls[0].output_tokens == 180
                assert calls[0].cost_cny == Decimal("0.002080")
                assert calls[0].outcome is AiModelCallOutcome.OK
                assert len(months) == 1
                assert months[0].used_tokens == 500
                assert months[0].reserved_tokens == 0
                assert all(r.status is AiQuotaReservationStatus.SETTLED for r in reservations)

                # --- 反例 3B：单步撤销绝不退还真实消耗的步数、Token 与 CNY 费用 ---
                undo_resp = client.post(
                    f"/api/v1/tenant/analysis/autonomous/tasks/{t1_id}/undo",
                    headers=hdr,
                )
                assert undo_resp.status_code == 200, undo_resp.text
                undo_body = undo_resp.json()
                assert undo_body["steps"][-1]["status"] == "undone"
                assert undo_body["used_steps"] == 1
                assert undo_body["used_tokens"] == 500
                assert undo_body["remaining_tokens"] == 1500
                assert Decimal(str(undo_body["actual_cost_cny"])) == Decimal("0.002080")
                assert undo_body["tokens_is_estimated"] is False

                # --- 反例 2：任务剩余预算 600 Token，单步真实消耗 650 Token -> 记账完成且立即锁死 budget_exhausted ---
                calls_2: list[int] = []
                decisions_2 = [
                    (
                        250,
                        150,
                        {
                            "action_kind": "profile_schema",
                            "source_node": "N1",
                            "rationale": "第一步消耗 400 Token，剩余预算 600 Token。",
                        },
                    ),
                    (
                        450,
                        200,
                        {
                            "action_kind": "synthesize_findings",
                            "source_node": "N1",
                            "rationale": "第二步真实消耗 650 Token，触发超额预算锁定。",
                        },
                    ),
                ]
                model_2 = _make_usage_function_model(decisions_2, call_counter=calls_2)
                set_ai_override(app, get_ai_inner_model_builder, lambda _t, _to: (model_2, None))

                t2 = client.post(
                    "/api/v1/tenant/analysis/autonomous/tasks",
                    headers=hdr,
                    json={
                        "canvas_id": canvas_id,
                        "goal": "盘点市场采价结构并归纳异常",
                        "max_steps": 5,
                        "token_budget": 1000,
                    },
                )
                assert t2.status_code == 200, t2.text
                t2_id = t2.json()["id"]

                t2_s1 = client.post(f"/api/v1/tenant/analysis/autonomous/tasks/{t2_id}/step", headers=hdr, json={})
                assert t2_s1.status_code == 200, t2_s1.text
                assert t2_s1.json()["status"] == "running"
                assert t2_s1.json()["used_tokens"] == 400
                assert t2_s1.json()["remaining_tokens"] == 600

                # 第二步真实消耗 650 Token（超剩余 600）-> 该步记账完成且任务立即转入 budget_exhausted
                t2_s2 = client.post(f"/api/v1/tenant/analysis/autonomous/tasks/{t2_id}/step", headers=hdr, json={})
                assert t2_s2.status_code == 200, t2_s2.text
                t2_s2_body = t2_s2.json()
                assert t2_s2_body["status"] == "budget_exhausted"
                assert t2_s2_body["finished_at"] is not None
                assert t2_s2_body["used_steps"] == 2
                assert t2_s2_body["used_tokens"] == 1050
                assert t2_s2_body["remaining_tokens"] == 0
                assert t2_s2_body["steps"][-1]["tokens_used"] == 650
                assert t2_s2_body["steps"][-1]["tokens_is_estimated"] is False
                # Step1: (250*2 + 150*8)/1e6 = 0.001700; Step2: (450*2 + 200*8)/1e6 = 0.002500; sum = 0.004200
                assert Decimal(str(t2_s2_body["actual_cost_cny"])) == Decimal("0.004200")
                assert len(calls_2) == 2

                # 第三次推进必须返回 ANALYSIS_LIMIT 且零模型外发
                t2_s3 = client.post(f"/api/v1/tenant/analysis/autonomous/tasks/{t2_id}/step", headers=hdr, json={})
                assert t2_s3.status_code == 422 or t2_s3.status_code == 429 or t2_s3.status_code == 400, t2_s3.text
                assert t2_s3.json()["code"] == "ANALYSIS_LIMIT"
                assert len(calls_2) == 2

                # --- 主动洞察真实计量 + 存量历史估算任务共存下的预算看板区分 ---
                calls_pro: list[int] = []
                set_ai_override(
                    app,
                    get_ai_inner_model_builder,
                    lambda _t, _to: (
                        _make_usage_function_model(
                            [
                                (
                                    200,
                                    100,
                                    {
                                        "action_kind": "profile_schema",
                                        "source_node": "N1",
                                        "rationale": "主动洞察巡检消耗 300 真实 Token。",
                                        "proposed_findings": [
                                            {
                                                "category": "hypothesis",
                                                "title": "价格存在分布分化假设",
                                                "detail": "建议后续执行分组汇总核实。",
                                                "confidence": "medium",
                                            }
                                        ],
                                    },
                                )
                            ],
                            call_counter=calls_pro,
                        ),
                        None,
                    ),
                )
                pro_resp = client.post(
                    f"/api/v1/tenant/analysis/canvases/{canvas_id}/proactive-insights",
                    headers=hdr,
                    json={"goal": "巡检市场结构"},
                )
                assert pro_resp.status_code == 200, pro_resp.text
                pro_task_id = pro_resp.json()["task_id"]
                pro_detail = client.get(
                    f"/api/v1/tenant/analysis/autonomous/tasks/{pro_task_id}",
                    headers=hdr,
                ).json()
                assert pro_detail["used_tokens"] == 300
                assert pro_detail["tokens_is_estimated"] is False
                # (200*2 + 100*8)/1e6 = 0.001200 CNY
                assert Decimal(str(pro_detail["actual_cost_cny"])) == Decimal("0.001200")
                assert pro_detail["estimated_cost_micro_usd"] == 0

                # 写入 1 条升级前历史估算任务（450 估算 Token，1350 微美元），验证预算看板准确区分不混淆
                me_json = client.get("/api/v1/session/me", headers=hdr).json()
                asyncio.run(
                    _insert_legacy_pre_q2_01_task(
                        p_url,
                        tenant_id=tenant_a.tenant_id,
                        canvas_id=UUID(canvas_id),
                        owner_account_id=UUID(me_json["account"]["account_id"]),
                        owner_employee_id=UUID(me_json["employee"]["employee_id"]),
                        working_plan=before_canvas["definition"],
                    )
                )

                budget_resp = client.get(
                    "/api/v1/tenant/analysis/autonomous/budget",
                    headers=hdr,
                    params={"canvas_id": canvas_id},
                )
                assert budget_resp.status_code == 200, budget_resp.text
                budget = budget_resp.json()
                # 真实计量任务：t1(500) + t2(1050) + pro(300) = 1850 Token；历史估算任务：legacy(450)
                assert budget["total_actual_tokens"] == 1850
                assert budget["personal_actual_tokens"] == 1850
                assert budget["total_legacy_estimated_tokens"] == 450
                assert budget["personal_legacy_estimated_tokens"] == 450
                assert budget["total_used_tokens"] == 2300
                assert budget["actual_metered_tasks"] == 3
                assert budget["legacy_estimated_tasks"] == 1
                # 真实总费用：0.002080 + 0.004200 + 0.001200 = 0.007480 CNY
                assert Decimal(str(budget["total_actual_cost_cny"])) == Decimal("0.007480")
                assert Decimal(str(budget["personal_actual_cost_cny"])) == Decimal("0.007480")
                # 历史估算费用不被真实任务用硬编码 * 3 污染
                assert budget["total_estimated_cost_micro_usd"] == 1350
                assert budget["personal_estimated_cost_micro_usd"] == 1350
                assert budget["tokens_is_estimated"] is False
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_q2_02_platform_quota_exhausted_and_tenant_byok_metering(
    platform_admin_url: str,
) -> None:
    """验收反例 3A：平台月度额度枯竭返回 PLAN_LIMIT_EXCEEDED 且零损坏；租户自有密钥跳过平台月度扣减但保留真实计量。"""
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
                canvas_id, before_canvas = _create_market_canvas(client, hdr)
                real_model_id = asyncio.run(_seed_ai_chat_route(p_url, enc_key=enc_key))
                set_tenant_model_tier_grants(client, hdr, {real_model_id: "summary"})

                # 将平台月度额度压低至 100 Token（低于单次请求预留）
                asyncio.run(_set_platform_monthly_quota(p_url, 100))

                calls_blocked: list[int] = []
                set_ai_override(
                    app,
                    get_ai_inner_model_builder,
                    lambda _t, _to: (
                        _make_usage_function_model(
                            [
                                (
                                    300,
                                    100,
                                    {"action_kind": "profile_schema", "source_node": "N1", "rationale": "不应被调用"},
                                )
                            ],
                            call_counter=calls_blocked,
                        ),
                        None,
                    ),
                )
                t_quota = client.post(
                    "/api/v1/tenant/analysis/autonomous/tasks",
                    headers=hdr,
                    json={"canvas_id": canvas_id, "goal": "盘点结构并验证平台额度枯竭", "max_steps": 3},
                )
                assert t_quota.status_code == 200, t_quota.text
                t_quota_id = t_quota.json()["id"]

                blocked_resp = client.post(
                    f"/api/v1/tenant/analysis/autonomous/tasks/{t_quota_id}/step",
                    headers=hdr,
                    json={},
                )
                assert blocked_resp.status_code in (402, 403, 429), blocked_resp.text
                assert blocked_resp.json()["code"] == "PLAN_LIMIT_EXCEEDED"
                assert len(calls_blocked) == 0

                # 确认任务工作副本零损坏且平台无悬挂 RESERVED 预留
                after_blocked = client.get(
                    f"/api/v1/tenant/analysis/autonomous/tasks/{t_quota_id}",
                    headers=hdr,
                ).json()
                assert after_blocked["status"] == "running"
                assert after_blocked["used_steps"] == 0
                assert after_blocked["used_tokens"] == 0
                assert after_blocked["working_plan_json"] == before_canvas["definition"]
                months_b, res_b, calls_b = asyncio.run(_fetch_quota_and_calls(p_url, tenant_a.tenant_id))
                assert all(r.status is not AiQuotaReservationStatus.RESERVED for r in res_b)
                assert len(calls_b) == 0
                used_platform_before = months_b[0].used_tokens if months_b else 0

                # 切换租户自有密钥（key_source=TENANT）：跳过平台月度扣减，仍可推进并按真实计量入账 AiModelCall 与任务
                me_json = client.get("/api/v1/session/me", headers=hdr).json()
                asyncio.run(
                    _configure_tenant_byok_route(
                        p_url,
                        tenant_id=tenant_a.tenant_id,
                        model_id=real_model_id,
                        enc_key=enc_key,
                        actor_employee_id=UUID(me_json["employee"]["employee_id"]),
                    )
                )
                calls_byok: list[int] = []
                set_ai_override(
                    app,
                    get_ai_inner_model_builder,
                    lambda _t, _to: (
                        _make_usage_function_model(
                            [
                                (
                                    320,
                                    180,
                                    {
                                        "action_kind": "profile_schema",
                                        "source_node": "N1",
                                        "rationale": "租户自有密钥完成结构盘点并记录真实计量。",
                                    },
                                )
                            ],
                            call_counter=calls_byok,
                        ),
                        None,
                    ),
                )
                byok_step = client.post(
                    f"/api/v1/tenant/analysis/autonomous/tasks/{t_quota_id}/step",
                    headers=hdr,
                    json={},
                )
                assert byok_step.status_code == 200, byok_step.text
                byok_body = byok_step.json()
                assert len(calls_byok) == 1
                assert byok_body["used_tokens"] == 500
                assert byok_body["tokens_is_estimated"] is False
                assert Decimal(str(byok_body["actual_cost_cny"])) == Decimal("0.002080")
                assert byok_body["steps"][-1]["input_tokens"] == 320
                assert byok_body["steps"][-1]["output_tokens"] == 180

                months_a, res_a, calls_a = asyncio.run(_fetch_quota_and_calls(p_url, tenant_a.tenant_id))
                used_platform_after = months_a[0].used_tokens if months_a else 0
                assert used_platform_after == used_platform_before
                assert all(r.status is not AiQuotaReservationStatus.RESERVED for r in res_a)
                assert len(calls_a) == 1
                assert calls_a[0].key_source is AiKeySource.TENANT
                assert calls_a[0].input_tokens == 320
                assert calls_a[0].output_tokens == 180
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))
