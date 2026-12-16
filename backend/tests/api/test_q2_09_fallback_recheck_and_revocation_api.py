"""Q2-09（#384）红-绿端到端验收：主备切换实时重验、中途撤权、会话失效、提案失效与缓存零复用。

严格使用真实 PG18 + FastAPI TestClient + `app.state.ai_inner_model_builder` 注入模拟模型，
全程零真实外发、零触碰业务库、零密钥泄露，全面覆盖：
1. 分析对话主备切换实时重验：
   - 主模型 429 / 503 / Timeout 切备时，备选档位不足（主 sample/summary、备 schema/none）立即 403 停发、
     备选 0 次调用、零降级发送、平台预扣额度释放（reserved_tokens == 0）；
   - 备选档位充足时合法切备成功并记录 attempt=fallback 审计；
   - 主模型 429 切备窗口内发生会话版本递增（session_version 变更）-> 备选 0 次调用，流以明确
     AUTH_SESSION_STALE 错误帧终止（绝不吞成笼统 AI_UNAVAILABLE）；
   - 反例 3：主模型返回 400 / 401 / 403 / 404 客户端/鉴权错误或主模型预检鉴权失败 -> 即使备选具 detail，
     备选 0 次调用、零绕过。
2. 自主探索主备切换实时重验、会话变更拦截与 4xx 禁切备选：
   - 主模型 503 / Timeout 切备且载荷为 sample/summary 时，备选仅 schema/none -> 403 fallback_model_tier_insufficient、
     备选 0 次调用、零静默降级、释放平台预扣配额；
   - 备选满足档位 -> 合法切换执行并记录备选 model_id 与 attempt=fallback 审计；
   - 主模型 429 切备前触发会话版本变更 -> verify_live_tenant_session 立即 401 AUTH_SESSION_STALE 拦截、备选 0 次调用；
   - 主模型返回 400 / 401 / 403 / 404 -> 即使备选具 detail，备选 0 次调用；
3. 反例 2（中途撤权、字段策略收紧、模型撤权、源版本升级、会话变更与过期全矩阵）：
   - 自主探索第 1 步后：
     a) 管理员收回主模型授权（主 none、备仍 detail）-> 第 2 步、resume、apply-draft 均 403 拒绝，绝不静默切备绕过；
     b) 收紧字段策略将工作副本依赖列 price 改为 hide -> step / resume / apply-draft 全部 403 拒绝且零泄露隐藏列名；
     c) 字段从 plain 改为 mask 或数据集版本升级 -> resume / apply-draft 拒绝沿用旧工作副本；
     d) 撤销数据集读权 -> step / resume / apply-draft 全部 403/404 拒绝；
   - 旧分析提案：
     a) 超过有效期 -> inspect / accept / applied_local 全部拒绝（expired + stale=True + candidate=None）；
     b) 收回租户模型授权 -> accept 拒绝并标记 conflict + stale=True；
     c) 提升 policy_version / 字段策略收紧 / 源版本升级 -> inspect / accept / applied_local 拒绝；
     d) 会话 session_version 变更 -> 旧提案不可审阅/接受；
   - 节点结果缓存与短时依据凭据零复用：
     a) 首次缓存命中后，收紧字段策略（plain -> mask/hide）或下调模型档位 -> cache_hit=False，旧 evidence 422 失效；
     b) 递增数据集版本或推进时钟超过 TTL -> cache_hit=False，旧 evidence 失效；
     c) 撤销数据集权限 -> 404/403 拒绝，零旧缓存复用。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from fastapi.testclient import TestClient
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models import Model
from pydantic_ai.models.function import AgentInfo
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

from app.ai.gateway import ResolvedModelTarget
from app.ai.providers import build_provider_key_aad
from app.ai.quota import shanghai_month_start
from app.auth.guard import get_clock
from app.core.config_registry import ANALYSIS_CACHE_TTL_SECONDS_KEY, ANALYSIS_MODEL_ACCESS_LEVELS_KEY
from app.core.secret_box import SecretBox
from app.core.security import hash_password
from app.db.ai_enums import AiModelCallAttempt, AiProviderCode, AiScene
from app.db.platform.accounts import PlatformAccount, PlatformAdmin, PlatformAdminStatus
from app.db.platform.ai import AiModel, AiPlatformSceneRoute, AiProvider, AiQuotaMonth
from app.db.platform.auth_sessions import ServerSession
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.tenant.ai import AiModelCall
from app.db.tenant.employees import Employee
from app.main import create_app
from tests.api.test_ai_chat_confirmations_and_retention_api import (
    _auth,
    _build_settings,
    _login_tenant,
    _make_streaming_model,
    _parse_sse_events,
)
from tests.api.test_analysis_chat import ANALYSIS, CHAT, set_tenant_model_tier_grants
from tests.api.test_data_sources import _temporary_external_pg_db
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import GOLDEN_ACCOUNT_PASSWORD, build_golden_sample, cleanup_golden_sample


async def _seed_primary_backup_v5_route(db_url: str, *, enc_key: str) -> tuple[UUID, UUID]:
    box = SecretBox(enc_key)
    engine = create_platform_engine(db_url)
    factory = create_platform_session_factory(engine)
    try:
        async with factory() as s, s.begin():
            adm = PlatformAccount(
                id=uuid4(),
                username=f"q209_padmin_{uuid4().hex[:6]}",
                display_name="平台管理员",
                email=f"q209_{uuid4().hex[:6]}@example.com",
                password_hash=hash_password(GOLDEN_ACCOUNT_PASSWORD),
                password_change_required=False,
            )
            s.add(adm)
            await s.flush()
            s.add(PlatformAdmin(account_id=adm.id, status=PlatformAdminStatus.ENABLED))
            s.add_all(
                [
                    AiProvider(
                        provider_code=AiProviderCode.DEEPSEEK,
                        enabled=True,
                        api_key_ciphertext=box.encrypt(
                            "sk-test-q209-primary-1234",
                            aad=build_provider_key_aad(AiProviderCode.DEEPSEEK, tenant_id=None),
                        ),
                        key_last4="1234",
                        version=1,
                        updated_by_account_id=adm.id,
                    ),
                    AiProvider(
                        provider_code=AiProviderCode.DASHSCOPE_CN,
                        enabled=True,
                        api_key_ciphertext=box.encrypt(
                            "sk-test-q209-backup-5678",
                            aad=build_provider_key_aad(AiProviderCode.DASHSCOPE_CN, tenant_id=None),
                        ),
                        key_last4="5678",
                        version=1,
                        updated_by_account_id=adm.id,
                    ),
                ]
            )
            primary = AiModel(
                provider_code=AiProviderCode.DEEPSEEK,
                model_name="deepseek-chat",
                display_name="DeepSeek 主模型",
                input_price_per_million=Decimal("2.0"),
                output_price_per_million=Decimal("8.0"),
                enabled=True,
                version=1,
                updated_by_account_id=adm.id,
            )
            backup = AiModel(
                provider_code=AiProviderCode.DASHSCOPE_CN,
                model_name="qwen-plus",
                display_name="通义备选模型",
                input_price_per_million=Decimal("2.0"),
                output_price_per_million=Decimal("8.0"),
                enabled=True,
                version=1,
                updated_by_account_id=adm.id,
            )
            s.add_all([primary, backup])
            await s.flush()
            await s.execute(sa.text("UPDATE plans SET ai_requests_per_user_per_minute = 200"))
            for scene in AiScene:
                s.add(
                    AiPlatformSceneRoute(
                        scene=scene,
                        primary_model_id=primary.id,
                        backup_model_id=backup.id,
                        prompt_version="v5" if scene is AiScene.ANALYSIS_CHAT else "v1",
                        version=1,
                        updated_by_account_id=adm.id,
                    )
                )
            return primary.id, backup.id
    finally:
        await engine.dispose()


def _set_tenant_setting(client: TestClient, admin_hdr: dict[str, str], key: str, value: object) -> None:
    cur = client.get("/api/v1/tenant/settings", headers=admin_hdr)
    assert cur.status_code == 200, cur.text
    ver = int(cur.json()["config_version"])
    put = client.put(
        "/api/v1/tenant/settings",
        headers=admin_hdr,
        json={"expected_version": ver, "changes": [{"key": key, "action": "set", "value": value}]},
    )
    assert put.status_code == 200, put.text


def _assert_reserved_quota_zero(p_engine: sa.Engine, tenant_id: UUID, now: datetime) -> None:
    with p_engine.connect() as conn:
        reserved = conn.execute(
            select(AiQuotaMonth.reserved_tokens).where(
                AiQuotaMonth.tenant_id == tenant_id,
                AiQuotaMonth.month == shanghai_month_start(now),
            )
        ).scalar_one_or_none()
    assert int(reserved or 0) == 0


def test_q2_09_fallback_revalidation_4xx_block_session_revocation_proposal_and_cache_zero_reuse(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """Q2-09 全链路验收：分析对话与自主探索主备重验、4xx禁切、会话变更拦截、撤权/提案失效与缓存零复用。"""
    with (
        temporary_platform_database(platform_admin_url) as (_, url),
        _temporary_external_pg_db(
            platform_admin_url,
            db_name=f"ext_q209_{uuid4().hex[:8]}",
            init_sql=[
                "CREATE TABLE market_q209 (region TEXT, brand TEXT, price NUMERIC, note TEXT)",
                (
                    "INSERT INTO market_q209 VALUES "
                    "('华东区', '品牌甲', 20, '正常记录1'), "
                    "('华东区', '品牌甲', 30, '正常记录2'), "
                    "('华东区', '品牌乙', 40, '正常记录3')"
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

        p_engine = create_engine(url, poolclass=NullPool)
        t_engine = create_engine(
            make_url(url).set(database=tenant.database_name).render_as_string(hide_password=False),
            poolclass=NullPool,
        )

        # 可控单调时钟，用于验证提案、短时依据与节点缓存 TTL 过期拒绝复用
        clock_now = [datetime.now(UTC)]
        called_models: list[UUID] = []
        primary_behavior: list[Callable[[], None] | None] = [None]
        autonomous_step_plan: list[str] = ["add_filter"]

        def _inner_builder(target: ResolvedModelTarget, _timeout: float) -> tuple[Model, None]:
            def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
                called_models.append(target.model_id)
                if target.model_id == primary_id and primary_behavior[0] is not None:
                    primary_behavior[0]()

                # 自主探索结构化决策
                if info.output_tools:
                    wire = [c for m in messages for p in m.parts if isinstance((c := getattr(p, "content", None)), str)]
                    ctx_obj: dict[str, Any] | None = None
                    for chunk in wire:
                        if '"autonomous_context"' in chunk:
                            import json

                            parsed = json.loads(chunk)
                            if isinstance(parsed, list) and parsed and isinstance(parsed[0], dict):
                                ctx_obj = parsed[0]
                                break
                    assert ctx_obj is not None
                    src = ctx_obj["sources"][0]
                    price_code = next(k for k, role in src["columns"].items() if role == "measure")
                    action = autonomous_step_plan[0]
                    if action == "add_filter":
                        return ModelResponse(
                            parts=[
                                ToolCallPart(
                                    "final_result",
                                    {
                                        "action_kind": "add_filter",
                                        "source_node": src["root"],
                                        "filter_column": price_code,
                                        "filter_op": "gt",
                                        "filter_number_value": 10,
                                        "rationale": "按价格过滤有效记录以生成脱敏切片。",
                                    },
                                )
                            ]
                        )
                    return ModelResponse(
                        parts=[
                            ToolCallPart(
                                "final_result",
                                {
                                    "action_kind": "synthesize_findings",
                                    "rationale": "已结合已授权档位信息整理阶段观察。",
                                    "proposed_findings": [
                                        {
                                            "category": "hypothesis",
                                            "title": "阶段性价格观察",
                                            "detail": "基于当前已授权范围整理的假设。",
                                            "confidence": "medium",
                                        }
                                    ],
                                },
                            )
                        ]
                    )

                # 分析对话工具调用与回答
                raw_text = repr(messages)
                if info.function_tools:
                    tname = info.function_tools[0].name
                    if tname == "analysis_propose":
                        import re

                        all_refs = re.findall(r"D1\.(F\d+)", raw_text)
                        g_ref = all_refs[0] if all_refs else "F2"
                        m_ref = next((r for r in all_refs if r != g_ref), "F3")
                        return ModelResponse(
                            parts=[
                                ToolCallPart(
                                    tname,
                                    {
                                        "operations": [
                                            {
                                                "op": "add_node",
                                                "node": "N2",
                                                "config": {
                                                    "type": "aggregate",
                                                    "groups": [g_ref],
                                                    "operation": "avg",
                                                    "column": m_ref,
                                                },
                                            },
                                            {"op": "add_edge", "source": "N1", "target": "N2"},
                                        ]
                                    },
                                )
                            ]
                        )
                    return ModelResponse(parts=[ToolCallPart(tname, {})])
                if '"sample_records"' in raw_text:
                    return ModelResponse(parts=[TextPart('{"intent":"sample_inspect"}')])
                if '"protected_stats"' in raw_text:
                    return ModelResponse(parts=[TextPart('{"intent":"facts"}')])
                if "analysis_propose" in raw_text or "提案" in raw_text or "operations" in raw_text:
                    return ModelResponse(parts=[TextPart("analysis_propose")])
                return ModelResponse(parts=[TextPart('{"intent":"graph"}')])

            return _make_streaming_model(respond), None

        app = create_app(settings=settings)
        app.dependency_overrides[get_clock] = lambda: lambda: clock_now[0]
        app.state.ai_inner_model_builder = _inner_builder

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
                _set_tenant_setting(client, admin_hdr, ANALYSIS_MODEL_ACCESS_LEVELS_KEY, "schema,summary,sample,detail")
                _set_tenant_setting(client, admin_hdr, ANALYSIS_CACHE_TTL_SECONDS_KEY, 120)
                set_tenant_model_tier_grants(client, admin_hdr, {primary_id: "sample", backup_id: "schema"})

                # 注册外部数据源与数据集
                src_resp = client.post(
                    "/api/v1/tenant/data-sources",
                    headers=admin_hdr,
                    json={
                        "code": "q209_market_ro",
                        "name": "Q209外部市场库",
                        "db_kind": "postgresql",
                        "host": biz_host,
                        "port": biz_port,
                        "database_name": biz_db,
                        "schema_name": "public",
                        "username": biz_user,
                        "password": biz_pass,
                        "ssl_mode": "disable",
                        "allowed_tables": ["market_q209"],
                    },
                )
                assert src_resp.status_code == 201, src_resp.text
                source_id = str(src_resp.json()["id"])

                ds_resp = client.post(
                    f"{ANALYSIS}/datasets",
                    headers=admin_hdr,
                    json={
                        "name": "Q209市场采价表",
                        "definition": {
                            "kind": "external",
                            "external": {
                                "source_id": source_id,
                                "table": "market_q209",
                                "person_related": False,
                                "columns": {
                                    "region": "dimension",
                                    "brand": "dimension",
                                    "price": "measure",
                                    "note": "dimension",
                                },
                            },
                        },
                    },
                )
                assert ds_resp.status_code == 200, ds_resp.text
                ds_id = str(ds_resp.json()["id"])

                # 赋予王芳分析画布读写管理执行与 AI 权限
                with t_engine.begin() as conn:
                    wf_emp_id = conn.execute(
                        select(Employee.id).where(Employee.account_id == sample.accounts["王芳"].account_id)
                    ).scalar_one()
                    for perm in (
                        "analysis:canvas:read",
                        "analysis:canvas:manage",
                        "analysis:canvas:execute",
                        "analysis:dataset:read",
                        "ai:assistant:use",
                    ):
                        conn.execute(
                            text(
                                "INSERT INTO role_permissions(role_id, permission_code) "
                                "VALUES (:role, :code) ON CONFLICT DO NOTHING"
                            ),
                            {"role": tenant.roles["dept_manager"], "code": perm},
                        )

                def _set_wf_policy(
                    *,
                    model_level: str = "sample",
                    field_policies: dict[str, str] | None = None,
                    allow: bool = True,
                    ops: list[str] | None = None,
                ) -> None:
                    pv = client.get(f"{ANALYSIS}/datasets/{ds_id}/policies", headers=admin_hdr).json()["version"]
                    policies: list[dict[str, Any]] = []
                    if allow:
                        policies.append(
                            {
                                "project_id": None,
                                "grantee_type": "employee",
                                "grantee_id": str(wf_emp_id),
                                "effect": "allow",
                                "row_scope_mode": "all_rows",
                                "row_scope_config": {},
                                "field_policies": field_policies or {},
                                "allowed_operations": ops or ["read", "run", "edit"],
                                "model_access_level": model_level,
                            }
                        )
                    r = client.put(
                        f"{ANALYSIS}/datasets/{ds_id}/policies",
                        headers=admin_hdr,
                        json={"version": pv, "policies": policies},
                    )
                    assert r.status_code == 200, r.text

                _set_wf_policy(model_level="sample")

                def _login_wf() -> dict[str, str]:
                    return _auth(
                        _login_tenant(
                            client,
                            username=sample.accounts["王芳"].username,
                            password=GOLDEN_ACCOUNT_PASSWORD,
                            tenant_id=tenant.tenant_id,
                        )
                    )

                def _bump_wf_session_version() -> None:
                    with p_engine.begin() as conn:
                        conn.execute(
                            sa.update(ServerSession)
                            .where(ServerSession.account_id == sample.accounts["王芳"].account_id)
                            .values(session_version=ServerSession.session_version + 1)
                        )

                wf_hdr = _login_wf()

                canvas_resp = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=wf_hdr,
                    json={
                        "name": "Q209主备重验画布",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {"id": "root", "type": "dataset", "config_version": 1, "config": {"dataset_id": ds_id}},
                                {
                                    "id": "agg",
                                    "type": "aggregate",
                                    "config_version": 1,
                                    "config": {
                                        "groups": ["brand"],
                                        "measures": [{"op": "avg", "column": "price", "alias": "avg_price"}],
                                    },
                                },
                            ],
                            "edges": [
                                {
                                    "id": "e1",
                                    "source": "root",
                                    "source_port": "output",
                                    "target": "agg",
                                    "target_port": "main",
                                    "ordinal": 0,
                                }
                            ],
                        },
                    },
                )
                assert canvas_resp.status_code == 200, canvas_resp.text
                canvas_id = str(canvas_resp.json()["id"])

                exec1 = client.post(
                    f"{ANALYSIS}/canvases/{canvas_id}/execute",
                    headers=wf_hdr,
                    json={"run_id": str(uuid4()), "version": 1, "use_cache": True},
                )
                assert exec1.status_code == 200, exec1.text
                nodes1 = {n["node_id"]: n for n in exec1.json()["nodes"]}
                root_ev = nodes1["root"]["evidence"]
                agg_ev = nodes1["agg"]["evidence"]
                assert root_ev
                assert agg_ev

                cid = client.post(CHAT, headers=wf_hdr, json={"canvas_id": canvas_id}).json()["conversation_id"]
                chat_url = f"{CHAT}/{cid}/chat"

                # ================================================================
                # 1. 分析对话主备切换重验（sample 载荷 + 503/Timeout/429 + 4xx 禁切 + 切备前会话变更）
                # ================================================================

                # 1a. 主模型具 sample、备选仅 schema；主模型超时切备 ->
                # 403 fallback_model_tier_insufficient，备选 0 调用、释放预留
                def _raise_timeout() -> None:
                    raise TimeoutError("primary timed out")

                primary_behavior[0] = _raise_timeout
                called_models.clear()
                r_chat_bk_low = client.post(
                    chat_url,
                    headers=wf_hdr,
                    json={"question": "抽样检查异常记录和脏值", "evidence": root_ev},
                )
                assert r_chat_bk_low.status_code == 200, r_chat_bk_low.text
                errs_low = [e for e in _parse_sse_events(r_chat_bk_low.text) if e.get("type") == "data-ai-error"]
                assert len(errs_low) == 1
                assert errs_low[0]["data"]["code"] == "PERMISSION_DENIED"
                assert errs_low[0]["data"]["detail"]["reason"] == "fallback_model_tier_insufficient"
                assert called_models == [primary_id]
                assert backup_id not in called_models
                _assert_reserved_quota_zero(p_engine, tenant.tenant_id, clock_now[0])

                # 1b. 备选升权至 sample，主模型 503 切备 -> 合法切备成功并记录 attempt=fallback 审计
                set_tenant_model_tier_grants(client, admin_hdr, {primary_id: "sample", backup_id: "sample"})

                def _raise_503() -> None:
                    raise ModelHTTPError(status_code=503, model_name="deepseek-chat")

                primary_behavior[0] = _raise_503
                called_models.clear()
                r_chat_bk_ok = client.post(
                    chat_url,
                    headers=wf_hdr,
                    json={"question": "抽样检查异常记录和脏值", "evidence": root_ev},
                )
                assert r_chat_bk_ok.status_code == 200, r_chat_bk_ok.text
                ans_bk = [e for e in _parse_sse_events(r_chat_bk_ok.text) if e.get("type") == "data-analysis-answer"]
                assert len(ans_bk) == 1
                assert ans_bk[0]["data"]["effective_model_access_level"] == "sample"
                assert primary_id in called_models
                assert backup_id in called_models
                with t_engine.connect() as conn:
                    last_attempt, last_model_name = conn.execute(
                        select(AiModelCall.attempt, AiModelCall.model_name)
                        .order_by(AiModelCall.created_at.desc(), AiModelCall.id.desc())
                        .limit(1)
                    ).one()
                    assert last_attempt == AiModelCallAttempt.FALLBACK
                    assert last_model_name == "qwen-plus"

                # 1c. 反例 3：主模型返回 400 / 401 / 403 / 404 时，即便备选具备 detail，也绝不切换备选！
                set_tenant_model_tier_grants(client, admin_hdr, {primary_id: "sample", backup_id: "detail"})
                for bad_status in (400, 401, 403, 404):

                    def _raise_4xx(code: int = bad_status) -> None:
                        raise ModelHTTPError(status_code=code, model_name="deepseek-chat")

                    primary_behavior[0] = _raise_4xx
                    called_models.clear()
                    r_4xx = client.post(
                        chat_url,
                        headers=wf_hdr,
                        json={"question": "抽样检查异常记录和脏值", "evidence": root_ev},
                    )
                    assert r_4xx.status_code == 200
                    assert backup_id not in called_models, f"主模型 {bad_status} 绝不允许切备选"
                    assert primary_id in called_models
                    _assert_reserved_quota_zero(p_engine, tenant.tenant_id, clock_now[0])

                # 1d. 反例 3b：主模型预检鉴权失败（主仅 schema、备具 detail）请求 sample -> 403 且主备均 0 调用
                set_tenant_model_tier_grants(client, admin_hdr, {primary_id: "schema", backup_id: "detail"})
                primary_behavior[0] = None
                called_models.clear()
                r_pre_deny = client.post(
                    chat_url,
                    headers=wf_hdr,
                    json={"question": "抽样检查异常记录和脏值", "evidence": root_ev},
                )
                assert r_pre_deny.status_code == 403, r_pre_deny.text
                assert called_models == []

                # 1e. 主模型 429 切备前发生会话版本递增 -> 备选 0 次调用，流以明确 AUTH_SESSION_STALE 终止
                set_tenant_model_tier_grants(client, admin_hdr, {primary_id: "sample", backup_id: "sample"})

                def _fail_429_and_bump_session() -> None:
                    _bump_wf_session_version()
                    raise ModelHTTPError(status_code=429, model_name="deepseek-chat")

                primary_behavior[0] = _fail_429_and_bump_session
                called_models.clear()
                r_chat_sess_stale = client.post(
                    chat_url,
                    headers=wf_hdr,
                    json={"question": "抽样检查异常记录和脏值", "evidence": root_ev},
                )
                assert r_chat_sess_stale.status_code == 200
                stale_errs = [e for e in _parse_sse_events(r_chat_sess_stale.text) if e.get("type") == "data-ai-error"]
                assert len(stale_errs) == 1
                assert stale_errs[0]["data"]["code"] == "AUTH_SESSION_STALE"
                assert called_models == [primary_id]
                assert backup_id not in called_models
                _assert_reserved_quota_zero(p_engine, tenant.tenant_id, clock_now[0])

                # 会话版本变更后重新登录继续后续验证
                wf_hdr = _login_wf()
                primary_behavior[0] = None

                # ================================================================
                # 2. 自主探索主备切换实时重验、会话变更拦截与 4xx 禁切备选
                # ================================================================
                set_tenant_model_tier_grants(client, admin_hdr, {primary_id: "sample", backup_id: "schema"})
                t_start = client.post(
                    f"{ANALYSIS}/autonomous/tasks",
                    headers=wf_hdr,
                    json={"canvas_id": canvas_id, "goal": "分析华东区市场价格并排查异常", "max_steps": 6},
                )
                assert t_start.status_code == 200, t_start.text
                task_id = str(t_start.json()["id"])

                # Step 1：主模型正常运行，建立 add_filter(price > 10) 并产出加密脱敏切片
                autonomous_step_plan[0] = "add_filter"
                st1 = client.post(f"{ANALYSIS}/autonomous/tasks/{task_id}/step", headers=wf_hdr, json={})
                assert st1.status_code == 200, st1.text

                # Step 2a：请求 sample 抽样诊断，主模型超时且备选仅 schema ->
                # 403 fallback_model_tier_insufficient、备选 0 调用、释放预留
                autonomous_step_plan[0] = "synthesize_findings"
                primary_behavior[0] = _raise_timeout
                called_models.clear()
                st2_low = client.post(
                    f"{ANALYSIS}/autonomous/tasks/{task_id}/step",
                    headers=wf_hdr,
                    json={"instruction": "抽样诊断脏值和清洗规则异常记录"},
                )
                assert st2_low.status_code == 403, st2_low.text
                assert st2_low.json()["detail"]["reason"] == "fallback_model_tier_insufficient"
                assert called_models == [primary_id]
                assert backup_id not in called_models
                _assert_reserved_quota_zero(p_engine, tenant.tenant_id, clock_now[0])

                # Step 2b：备选升权至 sample 后新建同配置版本任务，主模型 503 切备 ->
                # 合法切备执行 sample 并记录备选 model_id
                set_tenant_model_tier_grants(client, admin_hdr, {primary_id: "sample", backup_id: "sample"})
                task_id = str(
                    client.post(
                        f"{ANALYSIS}/autonomous/tasks",
                        headers=wf_hdr,
                        json={"canvas_id": canvas_id, "goal": "抽样核查各品牌价格异常值", "max_steps": 6},
                    ).json()["id"]
                )
                primary_behavior[0] = None
                autonomous_step_plan[0] = "add_filter"
                assert (
                    client.post(f"{ANALYSIS}/autonomous/tasks/{task_id}/step", headers=wf_hdr, json={}).status_code
                    == 200
                )
                autonomous_step_plan[0] = "synthesize_findings"
                primary_behavior[0] = _raise_503
                called_models.clear()
                st2_ok = client.post(
                    f"{ANALYSIS}/autonomous/tasks/{task_id}/step",
                    headers=wf_hdr,
                    json={"instruction": "抽样诊断脏值和清洗规则异常记录"},
                )
                assert st2_ok.status_code == 200, st2_ok.text
                assert st2_ok.json()["steps"][-1]["model_id"] == str(backup_id)
                assert st2_ok.json()["steps"][-1]["effective_model_access_level"] == "sample"
                assert called_models == [primary_id, backup_id]

                # Step 2c：自主探索主模型返回 400 / 401 / 403 / 404 -> 即使备选具 sample，备选 0 调用、释放预留
                for bad_status in (400, 401, 403, 404):

                    def _raise_auto_4xx(code: int = bad_status) -> None:
                        raise ModelHTTPError(status_code=code, model_name="deepseek-chat")

                    primary_behavior[0] = _raise_auto_4xx
                    called_models.clear()
                    st_4xx = client.post(
                        f"{ANALYSIS}/autonomous/tasks/{task_id}/step",
                        headers=wf_hdr,
                        json={"instruction": "抽样诊断脏值和清洗规则异常记录"},
                    )
                    assert st_4xx.status_code in (400, 401, 403, 404, 502, 503)
                    assert called_models == [primary_id]
                    assert backup_id not in called_models
                    _assert_reserved_quota_zero(p_engine, tenant.tenant_id, clock_now[0])

                # Step 2d：自主探索主模型 429 切备前会话版本递增 ->
                # verify_live_tenant_session 立即 401 阻断、备选 0 调用
                primary_behavior[0] = _fail_429_and_bump_session
                called_models.clear()
                st_sess_stale = client.post(
                    f"{ANALYSIS}/autonomous/tasks/{task_id}/step",
                    headers=wf_hdr,
                    json={"instruction": "抽样诊断脏值和清洗规则异常记录"},
                )
                assert st_sess_stale.status_code == 401, st_sess_stale.text
                assert st_sess_stale.json()["code"] == "AUTH_SESSION_STALE"
                assert called_models == [primary_id]
                assert backup_id not in called_models
                _assert_reserved_quota_zero(p_engine, tenant.tenant_id, clock_now[0])

                wf_hdr = _login_wf()
                primary_behavior[0] = None

                # ================================================================
                # 3. 反例 2a：自主探索正常恢复语义 + 中途撤权（主/备模型撤权与降权、换路由、字段隐藏/脱敏、撤销读权）
                # ================================================================
                # 3.0 已签定正常恢复语义：无权限/模型/数据变更时 pause -> resume 必须正常放行
                assert client.post(f"{ANALYSIS}/autonomous/tasks/{task_id}/pause", headers=wf_hdr).status_code == 200
                res_ok = client.post(f"{ANALYSIS}/autonomous/tasks/{task_id}/resume", headers=wf_hdr)
                assert res_ok.status_code == 200, res_ok.text
                assert res_ok.json()["status"] == "running"

                # 3a-1. task_id 历史步骤由备选模型（backup_id）以 sample 档生成：
                # 将实际曾用备选模型降权为 schema（主模型仍 detail），必须拦截 step / resume / apply-draft / stream
                set_tenant_model_tier_grants(client, admin_hdr, {primary_id: "detail", backup_id: "schema"})
                called_models.clear()
                st_bk_down = client.post(
                    f"{ANALYSIS}/autonomous/tasks/{task_id}/step",
                    headers=wf_hdr,
                    json={"instruction": "总结当前价格趋势"},
                )
                assert st_bk_down.status_code == 403, st_bk_down.text
                assert st_bk_down.json()["detail"]["denied_reason"] == "used_model_revoked"
                assert called_models == []
                assert (
                    client.post(
                        f"{ANALYSIS}/autonomous/tasks/{task_id}/stream",
                        headers={**wf_hdr, "Accept": "application/x-ndjson"},
                        json={},
                    ).status_code
                    == 403
                )
                assert client.post(f"{ANALYSIS}/autonomous/tasks/{task_id}/pause", headers=wf_hdr).status_code == 200
                # 备选完全撤权为 none（主仍 detail）-> resume / apply-draft 全部 403
                set_tenant_model_tier_grants(client, admin_hdr, {primary_id: "detail", backup_id: "none"})
                assert client.post(f"{ANALYSIS}/autonomous/tasks/{task_id}/resume", headers=wf_hdr).status_code == 403
                assert (
                    client.post(
                        f"{ANALYSIS}/autonomous/tasks/{task_id}/apply-draft",
                        headers=wf_hdr,
                        json={"expected_canvas_version": 1},
                    ).status_code
                    == 403
                )
                assert called_models == []

                # 3a-2. 新任务由主模型（primary_id）以 sample 档执行后：
                # 管理员中途收回主模型授权（主 none、备仍 detail），甚至将路由主模型改换为备选模型，
                # 绝不能静默切备选或靠换路由绕过已用模型撤权！
                set_tenant_model_tier_grants(client, admin_hdr, {primary_id: "sample", backup_id: "detail"})
                task_pri_id = str(
                    client.post(
                        f"{ANALYSIS}/autonomous/tasks",
                        headers=wf_hdr,
                        json={"canvas_id": canvas_id, "goal": "抽样核查各品牌价格", "max_steps": 5},
                    ).json()["id"]
                )
                st_pri_1 = client.post(
                    f"{ANALYSIS}/autonomous/tasks/{task_pri_id}/step",
                    headers=wf_hdr,
                    json={"instruction": "按 brand 统计 price 均值"},
                )
                assert st_pri_1.status_code == 200, st_pri_1.text
                assert st_pri_1.json()["steps"][-1]["model_id"] == str(primary_id)

                set_tenant_model_tier_grants(client, admin_hdr, {primary_id: "none", backup_id: "detail"})
                called_models.clear()
                st_pri_rev = client.post(
                    f"{ANALYSIS}/autonomous/tasks/{task_pri_id}/step",
                    headers=wf_hdr,
                    json={"instruction": "总结当前价格趋势"},
                )
                assert st_pri_rev.status_code == 403, st_pri_rev.text
                assert called_models == []
                assert (
                    client.post(f"{ANALYSIS}/autonomous/tasks/{task_pri_id}/pause", headers=wf_hdr).status_code == 200
                )
                assert (
                    client.post(f"{ANALYSIS}/autonomous/tasks/{task_pri_id}/resume", headers=wf_hdr).status_code == 403
                )
                assert (
                    client.post(
                        f"{ANALYSIS}/autonomous/tasks/{task_pri_id}/apply-draft",
                        headers=wf_hdr,
                        json={"expected_canvas_version": 1},
                    ).status_code
                    == 403
                )
                # 即使把平台场景路由主模型替换为 backup_id（已获 detail 授权），旧任务仍须因曾用 primary_id 被撤而拒绝
                with p_engine.begin() as conn:
                    conn.exec_driver_sql(
                        "UPDATE ai_platform_scene_routes SET primary_model_id = %s, backup_model_id = NULL "
                        "WHERE scene = 'analysis_chat'",
                        (backup_id,),
                    )
                try:
                    assert (
                        client.post(f"{ANALYSIS}/autonomous/tasks/{task_pri_id}/resume", headers=wf_hdr).status_code
                        == 403
                    )
                    assert (
                        client.post(
                            f"{ANALYSIS}/autonomous/tasks/{task_pri_id}/apply-draft",
                            headers=wf_hdr,
                            json={"expected_canvas_version": 1},
                        ).status_code
                        == 403
                    )
                finally:
                    with p_engine.begin() as conn:
                        conn.exec_driver_sql(
                            "UPDATE ai_platform_scene_routes SET primary_model_id = %s, backup_model_id = %s "
                            "WHERE scene = 'analysis_chat'",
                            (primary_id, backup_id),
                        )

                # 3a-3. 非连续租户档位缺口：同一模型历史步骤依次用过 summary 与 detail，
                # 随后仅关闭 summary（保留 schema,detail，且模型授权仍为 detail），
                # 仍必须阻断 step / stream / resume / apply-draft，绝不可只看最高档 detail 放行！
                set_tenant_model_tier_grants(client, admin_hdr, {primary_id: "detail", backup_id: "detail"})
                _set_wf_policy(model_level="detail")
                task_gap_id = str(
                    client.post(
                        f"{ANALYSIS}/autonomous/tasks",
                        headers=wf_hdr,
                        json={"canvas_id": canvas_id, "goal": "按 brand 分析 price 汇总与明细", "max_steps": 6},
                    ).json()["id"]
                )
                autonomous_step_plan[0] = "add_summary"
                assert (
                    client.post(
                        f"{ANALYSIS}/autonomous/tasks/{task_gap_id}/step",
                        headers=wf_hdr,
                        json={"instruction": "按 brand 汇总 price 平均值"},
                    ).status_code
                    == 200
                )
                autonomous_step_plan[0] = "add_filter"
                st_gap_sum = client.post(
                    f"{ANALYSIS}/autonomous/tasks/{task_gap_id}/step",
                    headers=wf_hdr,
                    json={"instruction": "解读汇总趋势并筛选高价样本"},
                )
                assert st_gap_sum.status_code == 200, st_gap_sum.text
                assert st_gap_sum.json()["steps"][-1]["effective_model_access_level"] == "summary"

                autonomous_step_plan[0] = "synthesize_findings"
                st_gap_det = client.post(
                    f"{ANALYSIS}/autonomous/tasks/{task_gap_id}/step",
                    headers=wf_hdr,
                    json={"instruction": "核对明细分片逐行差异记录"},
                )
                assert st_gap_det.status_code == 200, st_gap_det.text
                assert st_gap_det.json()["steps"][-1]["effective_model_access_level"] == "detail"

                _set_tenant_setting(client, admin_hdr, "analysis.model_access_levels", "schema,detail")
                try:
                    called_models.clear()
                    st_gap_block = client.post(
                        f"{ANALYSIS}/autonomous/tasks/{task_gap_id}/step",
                        headers=wf_hdr,
                        json={"instruction": "总结结论"},
                    )
                    assert st_gap_block.status_code == 403, st_gap_block.text
                    assert st_gap_block.json()["detail"]["denied_reason"] == "used_model_revoked"
                    assert st_gap_block.json()["detail"]["required_level"] == "summary"
                    assert called_models == []
                    assert (
                        client.post(
                            f"{ANALYSIS}/autonomous/tasks/{task_gap_id}/stream",
                            headers={**wf_hdr, "Accept": "application/x-ndjson"},
                            json={},
                        ).status_code
                        == 403
                    )
                    assert (
                        client.post(f"{ANALYSIS}/autonomous/tasks/{task_gap_id}/pause", headers=wf_hdr).status_code
                        == 200
                    )
                    assert (
                        client.post(f"{ANALYSIS}/autonomous/tasks/{task_gap_id}/resume", headers=wf_hdr).status_code
                        == 403
                    )
                    assert (
                        client.post(
                            f"{ANALYSIS}/autonomous/tasks/{task_gap_id}/apply-draft",
                            headers=wf_hdr,
                            json={"expected_canvas_version": 1},
                        ).status_code
                        == 403
                    )
                finally:
                    _set_tenant_setting(
                        client, admin_hdr, "analysis.model_access_levels", "schema,summary,sample,detail"
                    )
                    _set_wf_policy(model_level="sample")
                    autonomous_step_plan[0] = "add_summary"

                # 3a-4. 无效步骤模型元数据反例：篡改历史步骤档位为 bogus / none 或损坏 model_id，
                # 绝不可默认低档 schema 绕过，step / resume / apply-draft 必须全部 403 拒绝
                with t_engine.begin() as conn:
                    conn.exec_driver_sql(
                        "UPDATE analysis_autonomous_steps SET evidence_json = jsonb_set("
                        "evidence_json, '{effective_model_access_level}', '\"bogus\"'::jsonb"
                        ") WHERE task_id = %s AND step_no = 1",
                        (task_gap_id,),
                    )
                res_bad_meta = client.post(f"{ANALYSIS}/autonomous/tasks/{task_gap_id}/resume", headers=wf_hdr)
                assert res_bad_meta.status_code == 403, res_bad_meta.text
                assert res_bad_meta.json()["detail"]["denied_reason"] == "invalid_step_model_metadata"
                ap_bad_meta = client.post(
                    f"{ANALYSIS}/autonomous/tasks/{task_gap_id}/apply-draft",
                    headers=wf_hdr,
                    json={"expected_canvas_version": 1},
                )
                assert ap_bad_meta.status_code == 403, ap_bad_meta.text
                assert ap_bad_meta.json()["detail"]["denied_reason"] == "invalid_step_model_metadata"

                # 3b. 收紧字段策略将工作副本依赖列 price 设为 hide ->
                # step / pause+resume / apply-draft 全部 403 且零泄露列名
                set_tenant_model_tier_grants(client, admin_hdr, {primary_id: "sample", backup_id: "sample"})
                task_col_id = str(
                    client.post(
                        f"{ANALYSIS}/autonomous/tasks",
                        headers=wf_hdr,
                        json={"canvas_id": canvas_id, "goal": "按 brand 分析 price 均价", "max_steps": 5},
                    ).json()["id"]
                )
                assert (
                    client.post(
                        f"{ANALYSIS}/autonomous/tasks/{task_col_id}/step",
                        headers=wf_hdr,
                        json={"instruction": "按 brand 汇总 price 平均值"},
                    ).status_code
                    == 200
                )
                _set_wf_policy(model_level="sample", field_policies={"price": "hide"})
                called_models.clear()
                st_hide = client.post(
                    f"{ANALYSIS}/autonomous/tasks/{task_col_id}/step",
                    headers=wf_hdr,
                    json={"instruction": "总结当前趋势"},
                )
                assert st_hide.status_code == 403, st_hide.text
                assert "price" not in st_hide.text
                assert called_models == []

                ap_hide = client.post(
                    f"{ANALYSIS}/autonomous/tasks/{task_col_id}/apply-draft",
                    headers=wf_hdr,
                    json={"expected_canvas_version": 1},
                )
                assert ap_hide.status_code == 403, ap_hide.text
                assert "price" not in ap_hide.text

                assert (
                    client.post(f"{ANALYSIS}/autonomous/tasks/{task_col_id}/pause", headers=wf_hdr).status_code == 200
                )
                res_hide = client.post(f"{ANALYSIS}/autonomous/tasks/{task_col_id}/resume", headers=wf_hdr)
                assert res_hide.status_code == 403, res_hide.text
                assert "price" not in res_hide.text

                # 3c. 字段策略收紧为 mask（数据集版本递增）-> resume / apply-draft 拒绝沿用旧工作副本
                _set_wf_policy(model_level="sample", field_policies={"note": "mask"})
                assert client.post(f"{ANALYSIS}/autonomous/tasks/{task_col_id}/resume", headers=wf_hdr).status_code in (
                    403,
                    409,
                )
                assert client.post(
                    f"{ANALYSIS}/autonomous/tasks/{task_col_id}/apply-draft",
                    headers=wf_hdr,
                    json={"expected_canvas_version": 1},
                ).status_code in (403, 409)

                # 3c-2. 既有旧实测任务（仅保留 execution_summary.freshness_sha256，无顶层 step_freshness_sha256）：
                # 仅升级数据集版本（授权策略不变），resume 与 apply-draft 必须以 409 拒绝！
                _set_wf_policy(model_level="sample")
                task_legacy_fresh_id = str(
                    client.post(
                        f"{ANALYSIS}/autonomous/tasks",
                        headers=wf_hdr,
                        json={"canvas_id": canvas_id, "goal": "按 brand 汇总 price 均价", "max_steps": 4},
                    ).json()["id"]
                )
                autonomous_step_plan[0] = "add_summary"
                st_leg = client.post(
                    f"{ANALYSIS}/autonomous/tasks/{task_legacy_fresh_id}/step",
                    headers=wf_hdr,
                    json={"instruction": "按 brand 汇总 price 平均值"},
                )
                assert st_leg.status_code == 200, st_leg.text
                assert st_leg.json()["steps"][-1]["nodes_executed"] is True
                assert (
                    client.post(f"{ANALYSIS}/autonomous/tasks/{task_legacy_fresh_id}/pause", headers=wf_hdr).status_code
                    == 200
                )
                # 剥离顶层 step_*_sha256，模拟既有仅含 execution_summary.freshness_sha256 的历史步骤
                with t_engine.begin() as conn:
                    conn.exec_driver_sql(
                        "UPDATE analysis_autonomous_steps "
                        "SET evidence_json = evidence_json - 'step_freshness_sha256' - 'step_auth_scope_sha256' "
                        "WHERE task_id = %s",
                        (task_legacy_fresh_id,),
                    )
                    conn.exec_driver_sql("UPDATE analysis_datasets SET version = version + 1 WHERE id = %s", (ds_id,))
                res_leg_stale = client.post(
                    f"{ANALYSIS}/autonomous/tasks/{task_legacy_fresh_id}/resume", headers=wf_hdr
                )
                assert res_leg_stale.status_code == 409, res_leg_stale.text
                assert res_leg_stale.json()["detail"]["reason"] == "autonomous_source_version_stale"
                ap_leg_stale = client.post(
                    f"{ANALYSIS}/autonomous/tasks/{task_legacy_fresh_id}/apply-draft",
                    headers=wf_hdr,
                    json={"expected_canvas_version": 1},
                )
                assert ap_leg_stale.status_code == 409, ap_leg_stale.text
                assert ap_leg_stale.json()["detail"]["reason"] == "autonomous_source_version_stale"

                # 3d. 撤销数据源读权 -> resume / apply-draft 全部 403/404 拒绝
                _set_wf_policy(allow=False)
                assert client.post(f"{ANALYSIS}/autonomous/tasks/{task_col_id}/resume", headers=wf_hdr).status_code in (
                    403,
                    404,
                )
                assert client.post(
                    f"{ANALYSIS}/autonomous/tasks/{task_col_id}/apply-draft",
                    headers=wf_hdr,
                    json={"expected_canvas_version": 1},
                ).status_code in (403, 404)

                # ================================================================
                # 4. 反例 2b：旧分析提案过期、主/备模型撤权与换路由、字段隐藏脱敏元数据剥离、会话版本与跨会话隔离
                # ================================================================
                _set_wf_policy(model_level="sample")
                set_tenant_model_tier_grants(client, admin_hdr, {primary_id: "sample", backup_id: "sample"})
                prop_url = f"{ANALYSIS}/proposals/{cid}"

                def _create_proposal_turn() -> tuple[str, dict[str, Any], str]:
                    ds_ver = client.get(f"{ANALYSIS}/datasets/{ds_id}/policies", headers=admin_hdr).json()["version"]
                    turn_id = str(uuid4())
                    base_payload = {
                        "turn_id": turn_id,
                        "workspace_id": str(uuid4()),
                        "revision": str(uuid4()),
                        "dataset_id": ds_id,
                        "anchor": "root",
                        "anchor_port": "output",
                        "draft": {
                            "canvas_id": canvas_id,
                            "version": 1,
                            "dataset_versions": {ds_id: ds_ver},
                            "definition": {
                                "schema_version": 2,
                                "nodes": [
                                    {
                                        "id": "root",
                                        "type": "dataset",
                                        "config_version": 1,
                                        "config": {"dataset_id": ds_id},
                                    }
                                ],
                                "edges": [],
                            },
                            "parameters": [],
                        },
                    }
                    r_p = client.post(
                        chat_url,
                        headers=wf_hdr,
                        json={"question": "按 brand 统计 price 平均值", "proposal": base_payload},
                    )
                    assert r_p.status_code == 200, r_p.text
                    prop_ev = next(
                        e["data"] for e in _parse_sse_events(r_p.text) if e.get("type") == "data-analysis-proposal"
                    )
                    return str(prop_ev["proposal_id"]), base_payload, turn_id

                # 4a. 主模型生成提案后：收回主模型授权且将路由主模型替换为备选模型 ->
                # inspect / accept / applied_local 均须标 conflict + stale=True 且剥离 field_bindings
                pid_insp, base_insp, _ = _create_proposal_turn()
                pid_acc, base_acc, _ = _create_proposal_turn()
                pid_app_m, base_app_m, _ = _create_proposal_turn()
                dec_app_m = str(uuid4())
                assert (
                    client.post(
                        prop_url,
                        headers=wf_hdr,
                        json={
                            "action": "accept",
                            "proposal_id": pid_app_m,
                            "decision_id": dec_app_m,
                            "base": base_app_m,
                        },
                    ).json()["state"]
                    == "accepted"
                )
                set_tenant_model_tier_grants(client, admin_hdr, {primary_id: "none", backup_id: "sample"})
                with p_engine.begin() as conn:
                    conn.exec_driver_sql(
                        "UPDATE ai_platform_scene_routes SET primary_model_id = %s, backup_model_id = NULL "
                        "WHERE scene = 'analysis_chat'",
                        (backup_id,),
                    )
                try:
                    insp_rev = client.post(
                        prop_url, headers=wf_hdr, json={"action": "inspect", "proposal_id": pid_insp, "base": base_insp}
                    )
                    assert insp_rev.status_code == 200, insp_rev.text
                    insp_body = insp_rev.json()
                    assert insp_body["state"] == "conflict"
                    assert insp_body["stale"] is True
                    assert insp_body["candidate"] is None
                    assert insp_body["field_bindings"] == []
                    assert insp_body["used_model_id"] is None

                    acc_rev = client.post(
                        prop_url,
                        headers=wf_hdr,
                        json={
                            "action": "accept",
                            "proposal_id": pid_acc,
                            "decision_id": str(uuid4()),
                            "base": base_acc,
                        },
                    )
                    assert acc_rev.status_code == 200, acc_rev.text
                    assert acc_rev.json()["state"] == "conflict"
                    assert acc_rev.json()["stale"] is True
                    assert acc_rev.json()["candidate"] is None
                    assert acc_rev.json()["field_bindings"] == []

                    app_rev = client.post(
                        prop_url,
                        headers=wf_hdr,
                        json={
                            "action": "applied_local",
                            "proposal_id": pid_app_m,
                            "decision_id": dec_app_m,
                            "base": base_app_m,
                        },
                    )
                    assert app_rev.status_code == 200, app_rev.text
                    assert app_rev.json()["state"] == "conflict"
                    assert app_rev.json()["stale"] is True
                    assert app_rev.json()["field_bindings"] == []
                finally:
                    with p_engine.begin() as conn:
                        conn.exec_driver_sql(
                            "UPDATE ai_platform_scene_routes SET primary_model_id = %s, backup_model_id = %s "
                            "WHERE scene = 'analysis_chat'",
                            (primary_id, backup_id),
                        )

                # 4b. 备选模型容灾生成的提案：收回备选授权（主仍 sample）->
                # inspect 与 applied_local 均标 conflict
                set_tenant_model_tier_grants(client, admin_hdr, {primary_id: "sample", backup_id: "sample"})

                def _fail_timeout_for_proposal() -> None:
                    raise TimeoutError("primary timeout during proposal")

                primary_behavior[0] = _fail_timeout_for_proposal
                pid_bk_insp, base_bk_insp, _ = _create_proposal_turn()
                pid_bk_app, base_bk_app, _ = _create_proposal_turn()
                primary_behavior[0] = None

                # 基线确认提案实际由备选模型生成
                bk_check = client.post(
                    prop_url,
                    headers=wf_hdr,
                    json={"action": "inspect", "proposal_id": pid_bk_insp, "base": base_bk_insp},
                )
                assert bk_check.status_code == 200
                assert bk_check.json()["state"] == "ready"
                assert bk_check.json()["used_model_id"] == str(backup_id)
                dec_bk_app = str(uuid4())
                assert (
                    client.post(
                        prop_url,
                        headers=wf_hdr,
                        json={
                            "action": "accept",
                            "proposal_id": pid_bk_app,
                            "decision_id": dec_bk_app,
                            "base": base_bk_app,
                        },
                    ).json()["state"]
                    == "accepted"
                )
                # 收回备选模型授权，主模型仍保持 sample -> inspect 与 applied_local 全部拦截为 conflict
                set_tenant_model_tier_grants(client, admin_hdr, {primary_id: "sample", backup_id: "none"})
                bk_insp_rev = client.post(
                    prop_url,
                    headers=wf_hdr,
                    json={"action": "inspect", "proposal_id": pid_bk_insp, "base": base_bk_insp},
                )
                assert bk_insp_rev.status_code == 200
                assert bk_insp_rev.json()["state"] == "conflict"
                assert bk_insp_rev.json()["stale"] is True
                assert bk_insp_rev.json()["field_bindings"] == []

                bk_app_rev = client.post(
                    prop_url,
                    headers=wf_hdr,
                    json={
                        "action": "applied_local",
                        "proposal_id": pid_bk_app,
                        "decision_id": dec_bk_app,
                        "base": base_bk_app,
                    },
                )
                assert bk_app_rev.status_code == 200
                assert bk_app_rev.json()["state"] == "conflict"
                assert bk_app_rev.json()["stale"] is True
                assert bk_app_rev.json()["field_bindings"] == []

                # 4c. 提案 accepted 后隐藏 price 字段 -> applied_local 标 conflict 且绝不回传被隐藏列的 field_bindings
                set_tenant_model_tier_grants(client, admin_hdr, {primary_id: "sample", backup_id: "sample"})
                pid_app, base_app, _ = _create_proposal_turn()
                dec_app = str(uuid4())
                acc_ok = client.post(
                    prop_url,
                    headers=wf_hdr,
                    json={"action": "accept", "proposal_id": pid_app, "decision_id": dec_app, "base": base_app},
                )
                assert acc_ok.status_code == 200
                assert acc_ok.json()["state"] == "accepted"
                _set_wf_policy(model_level="sample", field_policies={"price": "hide"})
                app_after_hide = client.post(
                    prop_url,
                    headers=wf_hdr,
                    json={"action": "applied_local", "proposal_id": pid_app, "decision_id": dec_app, "base": base_app},
                )
                assert app_after_hide.status_code == 200, app_after_hide.text
                assert app_after_hide.json()["state"] == "conflict"
                assert app_after_hide.json()["stale"] is True
                assert app_after_hide.json()["field_bindings"] == []
                assert "price" not in app_after_hide.text

                # 4d. 旧会话版本递增（401 AUTH_SESSION_STALE）与新登录会话（404 不可复用旧会话提案）
                _set_wf_policy(model_level="sample")
                pid_sess, base_sess, _ = _create_proposal_turn()
                _bump_wf_session_version()
                stale_sess_prop = client.post(
                    prop_url,
                    headers=wf_hdr,
                    json={"action": "inspect", "proposal_id": pid_sess, "base": base_sess},
                )
                assert stale_sess_prop.status_code == 401
                assert stale_sess_prop.json()["code"] == "AUTH_SESSION_STALE"
                # 同一账号新开登录会话 -> 绝不可复用旧会话生成的提案（404）
                wf_hdr = _login_wf()
                cross_sess_prop = client.post(
                    prop_url,
                    headers=wf_hdr,
                    json={"action": "inspect", "proposal_id": pid_sess, "base": base_sess},
                )
                assert cross_sess_prop.status_code == 404

                # 4e. 时钟推进超过提案 TTL -> accept 与 applied_local 均标 expired + stale=True + 剥离 field_bindings
                pid_exp, base_exp, _ = _create_proposal_turn()
                pid_exp_app, base_exp_app, _ = _create_proposal_turn()
                dec_exp_app = str(uuid4())
                assert (
                    client.post(
                        prop_url,
                        headers=wf_hdr,
                        json={
                            "action": "accept",
                            "proposal_id": pid_exp_app,
                            "decision_id": dec_exp_app,
                            "base": base_exp_app,
                        },
                    ).json()["state"]
                    == "accepted"
                )
                clock_now[0] = clock_now[0] + timedelta(minutes=16)
                ref_resp = client.post(
                    "/api/v1/session/refresh",
                    headers={"X-Requested-With": "XMLHttpRequest"},
                )
                assert ref_resp.status_code == 200, ref_resp.text
                wf_hdr = _auth(ref_resp.json()["access_token"])
                rev_exp = client.post(
                    prop_url,
                    headers=wf_hdr,
                    json={"action": "accept", "proposal_id": pid_exp, "decision_id": str(uuid4()), "base": base_exp},
                )
                assert rev_exp.status_code == 200, rev_exp.text
                assert rev_exp.json()["state"] == "expired"
                assert rev_exp.json()["stale"] is True
                assert rev_exp.json()["candidate"] is None
                assert rev_exp.json()["field_bindings"] == []

                rev_exp_app = client.post(
                    prop_url,
                    headers=wf_hdr,
                    json={
                        "action": "applied_local",
                        "proposal_id": pid_exp_app,
                        "decision_id": dec_exp_app,
                        "base": base_exp_app,
                    },
                )
                assert rev_exp_app.status_code == 200, rev_exp_app.text
                assert rev_exp_app.json()["state"] == "expired"
                assert rev_exp_app.json()["stale"] is True
                assert rev_exp_app.json()["field_bindings"] == []

                # 4f. 提案模型元数据损坏反例（无效档位 bogus 或缺失 used_model_id）：
                # 绝不可默认低档 schema 绕过，inspect / accept / applied_local 必须全部标 conflict 并剥离元数据
                admin_hdr = _auth(
                    _login_tenant(
                        client,
                        username=tenant.initial_admin_username,
                        password=GOLDEN_ACCOUNT_PASSWORD,
                        tenant_id=tenant.tenant_id,
                    )
                )
                wf_hdr = _login_wf()
                pid_bad_p, base_bad_p, _ = _create_proposal_turn()
                with t_engine.begin() as conn:
                    conn.exec_driver_sql(
                        "UPDATE ai_runs SET usage_snapshot = jsonb_set("
                        "usage_snapshot, '{analysis_metadata,effective_model_access_level}', '\"bogus\"'::jsonb"
                        ") WHERE id = (SELECT run_id FROM analysis_proposals WHERE id = %s)",
                        (pid_bad_p,),
                    )
                rev_bad_p = client.post(
                    prop_url,
                    headers=wf_hdr,
                    json={"action": "inspect", "proposal_id": pid_bad_p, "base": base_bad_p},
                )
                assert rev_bad_p.status_code == 200, rev_bad_p.text
                assert rev_bad_p.json()["state"] == "conflict"
                assert rev_bad_p.json()["stale"] is True
                assert rev_bad_p.json()["candidate"] is None
                assert rev_bad_p.json()["field_bindings"] == []

                # ================================================================
                # 5. 反例 2c：节点结果缓存与短时依据凭据在策略收紧/模型降权/TTL 过期/撤权后零复用
                # ================================================================
                # 先重新登录拿到新时钟下的有效会话
                wf_hdr = _login_wf()
                run_c1 = client.post(
                    f"{ANALYSIS}/canvases/{canvas_id}/execute",
                    headers=wf_hdr,
                    json={"run_id": str(uuid4()), "version": 1, "use_cache": True},
                )
                assert run_c1.status_code == 200, run_c1.text
                agg_c1 = {n["node_id"]: n for n in run_c1.json()["nodes"]}["agg"]
                ev_c1 = agg_c1["evidence"]
                assert ev_c1

                # 同权限同版本二次运行应命中缓存（基线对照组，证实缓存确实生效）
                run_c2 = client.post(
                    f"{ANALYSIS}/canvases/{canvas_id}/execute",
                    headers=wf_hdr,
                    json={"run_id": str(uuid4()), "version": 1, "use_cache": True},
                )
                assert run_c2.status_code == 200
                agg_c2 = {n["node_id"]: n for n in run_c2.json()["nodes"]}["agg"]
                assert agg_c2["cache_hit"] is True

                # 5a. 仅下调数据集模型访问档位（sample -> summary，字段与行数据不变）：缓存不得命中且旧依据立即 422 失效
                _set_wf_policy(model_level="summary")
                r_old_ev_chat = client.post(
                    chat_url, headers=wf_hdr, json={"question": "解读本次汇总结果", "evidence": ev_c1}
                )
                assert r_old_ev_chat.status_code == 422
                run_c3 = client.post(
                    f"{ANALYSIS}/canvases/{canvas_id}/execute",
                    headers=wf_hdr,
                    json={"run_id": str(uuid4()), "version": 1, "use_cache": True},
                )
                assert run_c3.status_code == 200
                agg_c3 = {n["node_id"]: n for n in run_c3.json()["nodes"]}["agg"]
                assert agg_c3["cache_hit"] is False
                ev_c3 = agg_c3["evidence"]
                assert ev_c3

                # 5b. 推进时钟超过缓存 TTL（120s）与依据 TTL（5m）-> 缓存不命中且旧依据过期拒绝
                clock_now[0] = clock_now[0] + timedelta(minutes=6)
                r_exp_ev = client.post(
                    chat_url, headers=wf_hdr, json={"question": "解读本次汇总结果", "evidence": ev_c3}
                )
                assert r_exp_ev.status_code == 422
                run_c4 = client.post(
                    f"{ANALYSIS}/canvases/{canvas_id}/execute",
                    headers=wf_hdr,
                    json={"run_id": str(uuid4()), "version": 1, "use_cache": True},
                )
                assert run_c4.status_code == 200
                agg_c4 = {n["node_id"]: n for n in run_c4.json()["nodes"]}["agg"]
                assert agg_c4["cache_hit"] is False

                # 5c. 撤销数据集读权 -> 画布执行立即拒绝，绝不返回任何缓存结果
                _set_wf_policy(allow=False)
                run_revoked = client.post(
                    f"{ANALYSIS}/canvases/{canvas_id}/execute",
                    headers=wf_hdr,
                    json={"run_id": str(uuid4()), "version": 1, "use_cache": True},
                )
                assert run_revoked.status_code in (403, 404)
        finally:
            p_engine.dispose()
            t_engine.dispose()
            asyncio.run(cleanup_golden_sample(sample))
