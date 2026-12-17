"""第九批交付整改（#423）真实 PG18 API、并发预算、冷备恢复与迁移回归测试。

覆盖：
1. BL-032D（Q54）：项目级与单用户月度 CNY 预算硬顶、不限额持续累计、月中启限/调低/禁用再开不重置已用金额、
   同一 run 多次真实调用、重复结算幂等（不双计）、超时释放（expired）后迟到结算不双扣预留、跨月锁定起始自然月、
   BYOK 与平台密钥均受预算约束、不可信/缺省 project_id 无法绕过画布/数据集真实项目预算、80% 单次站内预警及调高上限重置、
   真实多线程并发预留原子互斥与迁移 ade912340027 历史消费回填及 0 双前缀 CHECK 约束验证；
2. BL-039 & BL-040（Q16 / Q33）：可视化逐模型四档授权读写、损坏配置 Fail-Fast 告警与修复、
   AnalysisProposal.analysis_metadata 脱离 AiRun.usage_snapshot；节点助手只读代码解释（不发原码不建提案）
   与受控代码报错修复（封闭错误枚举 + 本地结构化语义 + SQL SHA-256 签章 + Python 开发权限 + 自定义逻辑拒绝覆写）；
3. BL-043（Q54）：模型访问记录大租户有界扫描与游标分页（覆盖 2,400+ 条记录、同微秒多记录集群、
   稀疏可见跨批不漏不重与单游标参数 422）；
4. BL-046 / BL-049 / BL-059 / BL-041：按项目分槽隔离新画布草稿、连续自动保存仅记一次 ANALYSIS_DRAFT_WRITE 审计、
   降权只读成员可丢弃残留个人草稿、已归档项目拦截新草稿校验/预览、导出列表 has_more/truncated、
   Python 节点缺 provenance 返回稳定 422、自主探索列表损坏工作副本隔离；
5. BL-050（Q8）：真实 pg_dump -> scripts.restore_tenant_db 自动化恢复 + COMMENT ON DATABASE 回填与三重核验。
"""

from __future__ import annotations

import asyncio
import io
import json
import secrets
import shutil
import subprocess
import threading
import time
from collections.abc import AsyncGenerator, Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from pydantic import SecretStr
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models import Model, ModelRequestParameters, StreamedResponse
from pydantic_ai.models.function import AgentInfo, FunctionStreamedResponse
from pydantic_ai.settings import ModelSettings
from pydantic_ai.usage import RequestUsage
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

from app.ai.budget import (
    finalize_cny_budgets,
    release_stale_cny_budget_reservations,
    reserve_cny_budgets,
)
from app.ai.gateway import ResolvedModelTarget
from app.ai.providers import build_provider_key_aad
from app.auth.guard import get_clock
from app.auth.permissions import (
    AI_ASSISTANT_USE,
    ANALYSIS_CANVAS_MANAGE,
    ANALYSIS_CANVAS_READ,
    ANALYSIS_DATASET_READ,
)
from app.core.ai_deps import get_ai_inner_model_builder
from app.core.config_registry import ANALYSIS_MODEL_ACCESS_LEVELS_KEY, ANALYSIS_MODEL_TIER_GRANTS_KEY
from app.core.errors import AppError, ErrorCode
from app.core.secret_box import SecretBox, generate_encryption_key
from app.core.settings import AppEnv, Settings
from app.db.ai_enums import AiKeySource, AiProviderCode, AiScene
from app.db.platform.ai import AiModel, AiPlatformSceneRoute, AiProvider
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.tenant.ai import (
    AiBudgetMonth,
    AiBudgetReservation,
    AiRun,
    AiTenantKey,
    AiTenantSceneRoute,
    AnalysisProposal,
)
from app.db.tenant.analysis import (
    AnalysisAutonomousTask,
    AnalysisCanvas,
    AnalysisModelAccessRecord,
    AnalysisProject,
)
from app.db.tenant.employees import Employee
from app.db.tenant.notifications import Notification
from app.main import create_app
from app.tenancy import dispose_all_tenant_engines, open_tenant_session
from app.tenancy.naming import tenant_identity_marker
from scripts import restore_tenant_db
from scripts._pg_admin import drop_database_force, lookup_database_and_comment, to_psycopg_dsn
from tests.ai_overrides import set_ai_override
from tests.api.test_analysis_chat import ANALYSIS, CHAT, _make_streaming_model, set_tenant_model_tier_grants
from tests.api.test_q2_01_autonomous_model_decision_api import _headers, _login_tenant
from tests.conftest import TEST_STORAGE_ROOT, temporary_platform_database
from tests.fixtures.permission_matrix_sample import build_golden_sample, cleanup_golden_sample


def _grant_role_perms(t_engine: sa.Engine, role_id: UUID, perms: tuple[str, ...]) -> None:
    with t_engine.begin() as conn:
        for perm in perms:
            conn.execute(
                text(
                    "INSERT INTO role_permissions(role_id, permission_code) "
                    "VALUES (:role, :code) ON CONFLICT DO NOTHING"
                ),
                {"role": role_id, "code": perm},
            )


def _build_settings(db_url: str, *, enc_key: str) -> Settings:
    return Settings(
        app_env=AppEnv.TEST,
        platform_database_url=SecretStr(db_url),
        token_signing_key=SecretStr(secrets.token_hex(32)),
        config_encryption_key=SecretStr(enc_key),
        file_storage_root=TEST_STORAGE_ROOT,
    )


async def _seed_v8_priced_model_and_routes(
    db_url: str,
    *,
    enc_key: str,
    input_price_per_million: Decimal = Decimal("100.00"),
    output_price_per_million: Decimal = Decimal("100.00"),
) -> UUID:
    """在平台库写入带明确单价的核准模型与 v8 analysis_chat 路由（零真实外发）。"""
    box = SecretBox(enc_key)
    engine = create_platform_engine(db_url)
    factory = create_platform_session_factory(engine)
    try:
        async with factory() as sess, sess.begin():
            existing = await sess.get(AiProvider, AiProviderCode.DEEPSEEK)
            if existing is None:
                sess.add(
                    AiProvider(
                        provider_code=AiProviderCode.DEEPSEEK,
                        enabled=True,
                        api_key_ciphertext=box.encrypt(
                            "sk-batch9-mock-key-1234567890",
                            aad=build_provider_key_aad(AiProviderCode.DEEPSEEK, tenant_id=None),
                        ),
                        key_last4="7890",
                        dev_base_url=None,
                        version=1,
                    )
                )
            model = AiModel(
                provider_code=AiProviderCode.DEEPSEEK,
                model_name=f"deepseek-b9-{uuid4().hex[:6]}",
                display_name="Batch9 定价模拟模型",
                input_price_per_million=input_price_per_million,
                output_price_per_million=output_price_per_million,
                enabled=True,
                version=1,
            )
            sess.add(model)
            await sess.flush()
            for scene in AiScene:
                pv = "v8" if scene is AiScene.ANALYSIS_CHAT else "v1"
                row = await sess.get(AiPlatformSceneRoute, scene)
                if row is None:
                    sess.add(
                        AiPlatformSceneRoute(
                            scene=scene,
                            primary_model_id=model.id,
                            backup_model_id=None,
                            prompt_version=pv,
                            version=1,
                        )
                    )
                else:
                    row.primary_model_id = model.id
                    row.backup_model_id = None
                    row.prompt_version = pv
                    row.version += 1
            return model.id
    finally:
        await engine.dispose()


def _set_tenant_config(client: TestClient, hdr: dict[str, str], key: str, value: object) -> None:
    cur = client.get("/api/v1/tenant/settings", headers=hdr)
    assert cur.status_code == 200, cur.text
    ver = int(cur.json()["config_version"])
    r = client.put(
        "/api/v1/tenant/settings",
        headers=hdr,
        json={"expected_version": ver, "changes": [{"key": key, "action": "set", "value": value}]},
    )
    assert r.status_code == 200, r.text


def _parse_sse_events(raw: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for line in raw.splitlines():
        if not line.startswith("data: "):
            continue
        payload = line.removeprefix("data: ").strip()
        if payload == "[DONE]":
            continue
        events.append(json.loads(payload))
    return events


def _make_fixed_usage_streaming_model(
    respond: Callable[[list[ModelMessage], AgentInfo], ModelResponse],
    *,
    usage: RequestUsage,
) -> Model:
    inner = _make_streaming_model(respond)

    class _ExactUsageStream(FunctionStreamedResponse):
        @property
        def usage(self) -> RequestUsage:
            return usage

    class _FixedUsageModel(Model):
        def __init__(self) -> None:
            super().__init__()

        @property
        def model_name(self) -> str:
            return inner.model_name

        @property
        def system(self) -> str:
            return inner.system

        async def request(
            self,
            messages: list[ModelMessage],
            model_settings: ModelSettings | None,
            model_request_parameters: ModelRequestParameters,
        ) -> ModelResponse:
            return await inner.request(messages, model_settings, model_request_parameters)

        @asynccontextmanager
        async def request_stream(
            self,
            messages: list[ModelMessage],
            model_settings: ModelSettings | None,
            model_request_parameters: ModelRequestParameters,
            run_context: object = None,
        ) -> AsyncGenerator[StreamedResponse]:
            del run_context
            async with inner.request_stream(
                messages,
                model_settings,
                model_request_parameters,
            ) as stream:
                assert isinstance(stream, FunctionStreamedResponse)
                yield _ExactUsageStream(
                    model_request_parameters=stream.model_request_parameters,
                    _model_name=stream._model_name,
                    _iter=stream._iter,
                )

    return _FixedUsageModel()


def test_bl032d_budget_state_machine_concurrency_backfill_byok_and_checks(
    platform_admin_url: str,
) -> None:
    """BL-032D & BL-048：预算全状态机、并发互斥、跨月锁定、BYOK 与画布归属防绕过、迁移双前缀 CHECK 清零。"""
    with temporary_platform_database(platform_admin_url) as (_, db_url):
        sample = asyncio.run(build_golden_sample(db_url))
        tenant = sample.tenants["A"]
        enc_key = generate_encryption_key()
        settings = _build_settings(db_url, enc_key=enc_key)
        model_id = asyncio.run(
            _seed_v8_priced_model_and_routes(
                db_url,
                enc_key=enc_key,
                input_price_per_million=Decimal("100.00"),
                output_price_per_million=Decimal("100.00"),
            )
        )
        t_url = make_url(db_url).set(database=tenant.database_name).render_as_string(hide_password=False)
        t_engine = create_engine(t_url, poolclass=NullPool)
        clock_now = [datetime(2026, 12, 18, 10, 0, tzinfo=UTC)]
        provider_dispatches = [0]

        def _priced_model_builder(_target: ResolvedModelTarget, _timeout: float) -> tuple[Model, None]:
            def _respond(_msgs: list[ModelMessage], info: AgentInfo) -> ModelResponse:
                provider_dispatches[0] += 1
                # 10,000 input + 0 output @ 100 元/百万 = 精确 1.00 元/次
                usage = RequestUsage(input_tokens=10_000, output_tokens=0)
                if info.function_tools:
                    return ModelResponse(parts=[ToolCallPart(info.function_tools[0].name, {})], usage=usage)
                return ModelResponse(parts=[TextPart('{"intent":"graph"}')], usage=usage)

            return _make_fixed_usage_streaming_model(
                _respond, usage=RequestUsage(input_tokens=10_000, output_tokens=0)
            ), None

        app = create_app(settings=settings)
        app.dependency_overrides[get_clock] = lambda: lambda: clock_now[0]
        set_ai_override(app, get_ai_inner_model_builder, _priced_model_builder)

        try:
            # 0. BL-048 迁移验收：租户库零残留双前缀 CHECK 约束（ck_<table>_ck_<table>_*）
            with t_engine.connect() as conn:
                dup_checks = conn.execute(
                    text(
                        "SELECT r.relname, c.conname FROM pg_constraint c "
                        "JOIN pg_class r ON r.oid = c.conrelid "
                        "JOIN pg_namespace n ON n.oid = r.relnamespace "
                        "WHERE n.nspname = current_schema() AND c.contype = 'c' "
                        "AND c.conname LIKE 'ck_' || r.relname || '_ck_' || r.relname || '_%'"
                    )
                ).all()
                assert dup_checks == [], f"存在未规范化的双前缀 CHECK 约束：{dup_checks}"

            with TestClient(app, base_url="https://testserver") as client:
                admin_hdr = _headers(
                    _login_tenant(
                        client,
                        username=tenant.initial_admin_username,
                        tenant_id=tenant.tenant_id,
                    )
                )
                _set_tenant_config(client, admin_hdr, ANALYSIS_MODEL_ACCESS_LEVELS_KEY, "none,schema,summary")
                set_tenant_model_tier_grants(client, admin_hdr, {model_id: "summary"})

                # 创建带月度预算 3.00 元的项目与归属画布
                proj_r = client.post(
                    f"{ANALYSIS}/projects",
                    headers=admin_hdr,
                    json={"name": "预算守卫项目", "monthly_budget_cny": "3.00"},
                )
                assert proj_r.status_code == 200, proj_r.text
                proj_id = UUID(proj_r.json()["id"])
                proj_detail = client.get(f"{ANALYSIS}/projects/{proj_id}", headers=admin_hdr)
                assert proj_detail.status_code == 200, proj_detail.text
                assert Decimal(str(proj_detail.json()["monthly_budget_cny"])) == Decimal("3.00")

                ds_r = client.post(
                    f"{ANALYSIS}/datasets",
                    headers=admin_hdr,
                    json={"name": "预算部门表", "project_id": str(proj_id), "definition": {"kind": "departments"}},
                )
                assert ds_r.status_code == 200, ds_r.text
                ds_id = ds_r.json()["id"]
                with t_engine.connect() as conn:
                    admin_emp_for_ds = conn.execute(
                        sa.select(Employee.id).where(Employee.account_id == tenant.initial_admin_account_id)
                    ).scalar_one()
                pv_ds = client.get(f"{ANALYSIS}/datasets/{ds_id}/policies", headers=admin_hdr).json()["version"]
                assert (
                    client.put(
                        f"{ANALYSIS}/datasets/{ds_id}/policies",
                        headers=admin_hdr,
                        json={
                            "version": pv_ds,
                            "policies": [
                                {
                                    "project_id": str(proj_id),
                                    "grantee_type": "employee",
                                    "grantee_id": str(admin_emp_for_ds),
                                    "effect": "allow",
                                    "row_scope_mode": "department_domain",
                                    "row_scope_config": {},
                                    "field_policies": {},
                                    "allowed_operations": ["read", "run", "edit"],
                                    "model_access_level": "summary",
                                }
                            ],
                        },
                    ).status_code
                    == 200
                )

                cv_r = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=admin_hdr,
                    json={
                        "name": "项目预算画布",
                        "project_id": str(proj_id),
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {"id": "n1", "type": "dataset", "config_version": 1, "config": {"dataset_id": ds_id}}
                            ],
                            "edges": [],
                        },
                    },
                )
                assert cv_r.status_code == 200, cv_r.text
                canvas_id = cv_r.json()["id"]

                # 1) 不限单用户上限时发起调用：仍持续累计用户与项目已用金额（1.00 * 2 次工具轮 = 2.00 元）
                conv_id = client.post(CHAT, headers=admin_hdr, json={"canvas_id": canvas_id}).json()["conversation_id"]
                r_uncapped = client.post(f"{CHAT}/{conv_id}/chat", headers=admin_hdr, json={"question": "解释画布结构"})
                assert r_uncapped.status_code == 200, r_uncapped.text
                assert provider_dispatches[0] == 2

                usage_r = client.get("/api/v1/tenant/ai/usage", headers=admin_hdr)
                assert usage_r.status_code == 200, usage_r.text
                assert usage_r.json()["user_monthly_budget_cny"] is None
                assert Decimal(str(usage_r.json()["user_monthly_used_cost_cny"])) == Decimal("2.000000")

                # 2) 中途启用单用户预算 2.50 元（不得重置已累计的 2.00 元），再调低、禁用、重开均保留累计用量
                b1 = client.put(
                    "/api/v1/tenant/ai/budget-settings",
                    headers=admin_hdr,
                    json={"user_monthly_budget_cny": "2.50", "budget_warn_percent": 80, "expected_version": 0},
                )
                assert b1.status_code == 200, b1.text
                assert b1.json()["version"] == 1
                # 乐观锁冲突返回 409
                b_conflict = client.put(
                    "/api/v1/tenant/ai/budget-settings",
                    headers=admin_hdr,
                    json={"user_monthly_budget_cny": "3.00", "budget_warn_percent": 80, "expected_version": 0},
                )
                assert b_conflict.status_code == 409
                # 禁用（null）后再重新开启 2.00 元（与已用 2.00 相等）-> 后续请求必须硬拦截且零外发
                b2 = client.put(
                    "/api/v1/tenant/ai/budget-settings",
                    headers=admin_hdr,
                    json={"user_monthly_budget_cny": None, "budget_warn_percent": 80, "expected_version": 1},
                )
                assert b2.status_code == 200
                b3 = client.put(
                    "/api/v1/tenant/ai/budget-settings",
                    headers=admin_hdr,
                    json={"user_monthly_budget_cny": "2.00", "budget_warn_percent": 80, "expected_version": 2},
                )
                assert b3.status_code == 200
                dispatches_before_block = provider_dispatches[0]
                r_blocked = client.post(f"{CHAT}/{conv_id}/chat", headers=admin_hdr, json={"question": "解释画布结构"})
                assert r_blocked.status_code == 200
                block_errs = [e for e in _parse_sse_events(r_blocked.text) if e.get("type") == "data-ai-error"]
                assert block_errs
                assert block_errs[0]["data"]["code"] == "PLAN_LIMIT_EXCEEDED"
                assert provider_dispatches[0] == dispatches_before_block

                # 3) BYOK（租户自有密钥）同样受项目预算硬拦截，且调用方不传 project_id 仍按画布权威项目拦截
                box = SecretBox(enc_key)
                with t_engine.begin() as conn:
                    admin_emp_id = conn.execute(
                        sa.select(Employee.id).where(Employee.account_id == tenant.initial_admin_account_id)
                    ).scalar_one()
                    conn.execute(
                        sa.insert(AiTenantKey).values(
                            provider_code=AiProviderCode.DEEPSEEK,
                            api_key_ciphertext=box.encrypt(
                                "sk-tenant-byok-key-9999999999",
                                aad=build_provider_key_aad(AiProviderCode.DEEPSEEK, tenant_id=tenant.tenant_id),
                            ),
                            key_last4="9999",
                            version=1,
                            updated_by_employee_id=admin_emp_id,
                        )
                    )
                    conn.execute(
                        sa.insert(AiTenantSceneRoute).values(
                            scene=AiScene.ANALYSIS_CHAT,
                            key_source=AiKeySource.TENANT,
                            primary_model_id=model_id,
                            backup_model_id=None,
                            prompt_version="v8",
                            version=1,
                            updated_by_employee_id=admin_emp_id,
                        )
                    )
                # 放宽单用户上限至 100 元，但将项目上限收紧至 2.00 元（项目已用 2.00）-> BYOK 调用必须被项目预算硬拦截
                b4 = client.put(
                    "/api/v1/tenant/ai/budget-settings",
                    headers=admin_hdr,
                    json={"user_monthly_budget_cny": "100.00", "budget_warn_percent": 80, "expected_version": 3},
                )
                assert b4.status_code == 200
                proj_cur = client.get(f"{ANALYSIS}/projects", headers=admin_hdr).json()["items"]
                p_ver = next(p["version"] for p in proj_cur if p["id"] == str(proj_id))
                p_upd = client.patch(
                    f"{ANALYSIS}/projects/{proj_id}",
                    headers=admin_hdr,
                    json={"monthly_budget_cny": "2.00", "version": p_ver},
                )
                assert p_upd.status_code == 200, p_upd.text
                p_after = client.get(f"{ANALYSIS}/projects/{proj_id}", headers=admin_hdr)
                assert p_after.status_code == 200, p_after.text
                assert Decimal(str(p_after.json()["current_month_used_cost_cny"])) == Decimal("2.000000")

                dispatches_before_byok = provider_dispatches[0]
                r_byok_block = client.post(
                    f"{CHAT}/{conv_id}/chat",
                    headers=admin_hdr,
                    json={"question": "解释画布结构"},
                )
                assert r_byok_block.status_code == 200
                byok_errs = [e for e in _parse_sse_events(r_byok_block.text) if e.get("type") == "data-ai-error"]
                assert byok_errs
                assert byok_errs[0]["data"]["code"] == "PLAN_LIMIT_EXCEEDED"
                assert provider_dispatches[0] == dispatches_before_byok

                # 4) 预算原语核心不变量实测：
                #    - 同一 run 多次真实调用
                #    - 终态重复结算严格幂等（绝不双计）
                #    - 超时僵死释放 (reserved -> expired) 后迟到结算 (expired -> settled) 不双扣预留且准确入账
                #    - 跨月调用锁定起始自然月（2026-12-31 23:59 CST -> 2027-01-01 00:01 CST 记入 2026-12）
                #    - 达到 80% 仅推 1 次主动站内通知，调高上限后重置可再次触发
                #    - 多线程并发原子预留互斥（cap=10.00, used=9.00, est=0.60 -> 仅 1 个线程成功）
                async def _verify_budget_primitives() -> None:
                    p_eng = create_platform_engine(db_url)
                    p_fac = create_platform_session_factory(p_eng)
                    try:
                        # 将项目上限提高至 10.00 元（重置预警锁）
                        async with (
                            p_fac() as ps,
                            open_tenant_session(tenant.tenant_id, platform_session=ps) as ts,
                        ):
                            await ts.execute(
                                sa.update(AnalysisProject)
                                .where(AnalysisProject.id == proj_id)
                                .values(monthly_budget_cny=Decimal("10.00"))
                            )
                            await ts.execute(
                                sa.update(AiBudgetMonth)
                                .where(AiBudgetMonth.scope_type == "project", AiBudgetMonth.scope_id == proj_id)
                                .values(warned_at=None)
                            )
                            await ts.commit()

                        shared_run_id = uuid4()
                        t0 = datetime(2026, 12, 31, 15, 59, 55, tzinfo=UTC)  # Asia/Shanghai 2026-12-31 23:59:55
                        t1 = datetime(2026, 12, 31, 16, 0, 5, tzinfo=UTC)  # Asia/Shanghai 2027-01-01 00:00:05

                        # 4a) 同一 run 连续两次调用：第 1 次正常跨月结算 3.00 元，并重放结算 2 次验证零双计
                        async with p_fac() as ps:
                            async with open_tenant_session(tenant.tenant_id, platform_session=ps) as ts:
                                h1 = await reserve_cny_budgets(
                                    ts,
                                    account_id=tenant.initial_admin_account_id,
                                    employee_id=admin_emp_id,
                                    run_id=shared_run_id,
                                    project_ids=(proj_id,),
                                    estimated_cost_cny=Decimal("1.00"),
                                    now=t0,
                                )
                                await ts.commit()
                            async with open_tenant_session(tenant.tenant_id, platform_session=ps) as ts:
                                await finalize_cny_budgets(
                                    ts,
                                    platform_session=ps,
                                    tenant_id=tenant.tenant_id,
                                    account_id=tenant.initial_admin_account_id,
                                    employee_id=admin_emp_id,
                                    reservation_handles=h1,
                                    actual_cost_cny=Decimal("3.00"),
                                    settle=True,
                                    now=t1,
                                )
                                # 终态重放：绝不双计
                                await finalize_cny_budgets(
                                    ts,
                                    platform_session=ps,
                                    tenant_id=tenant.tenant_id,
                                    account_id=tenant.initial_admin_account_id,
                                    employee_id=admin_emp_id,
                                    reservation_handles=h1,
                                    actual_cost_cny=Decimal("3.00"),
                                    settle=True,
                                    now=t1,
                                )
                                await ts.commit()

                        # 4b) 同 run 第 2 次调用：预留 1.50 -> 超时 15 分钟标为 expired
                        #     -> 迟到结算 4.00 元（总计 2+3+4=9.00 >= 80% 触发 1 次通知）
                        async with p_fac() as ps:
                            async with open_tenant_session(tenant.tenant_id, platform_session=ps) as ts:
                                h2 = await reserve_cny_budgets(
                                    ts,
                                    account_id=tenant.initial_admin_account_id,
                                    employee_id=admin_emp_id,
                                    run_id=shared_run_id,
                                    project_ids=(proj_id,),
                                    estimated_cost_cny=Decimal("1.50"),
                                    now=t0,
                                )
                                await ts.commit()
                            async with open_tenant_session(tenant.tenant_id, platform_session=ps) as ts:
                                reaped = await release_stale_cny_budget_reservations(
                                    ts,
                                    now=t0 + timedelta(minutes=15),
                                )
                                assert reaped == len(h2)
                                # 预留额应归 0 且状态为 expired
                                res_statuses = set(
                                    (
                                        await ts.scalars(
                                            sa.select(AiBudgetReservation.status).where(
                                                AiBudgetReservation.id.in_([h.reservation_id for h in h2])
                                            )
                                        )
                                    ).all()
                                )
                                assert res_statuses == {"expired"}
                                await ts.commit()
                            # 迟到结算 + 重放
                            async with open_tenant_session(tenant.tenant_id, platform_session=ps) as ts:
                                await finalize_cny_budgets(
                                    ts,
                                    platform_session=ps,
                                    tenant_id=tenant.tenant_id,
                                    account_id=tenant.initial_admin_account_id,
                                    employee_id=admin_emp_id,
                                    reservation_handles=h2,
                                    actual_cost_cny=Decimal("4.00"),
                                    settle=True,
                                    now=t0 + timedelta(minutes=16),
                                )
                                await finalize_cny_budgets(
                                    ts,
                                    platform_session=ps,
                                    tenant_id=tenant.tenant_id,
                                    account_id=tenant.initial_admin_account_id,
                                    employee_id=admin_emp_id,
                                    reservation_handles=h2,
                                    actual_cost_cny=Decimal("4.00"),
                                    settle=True,
                                    now=t0 + timedelta(minutes=16),
                                )
                                await ts.commit()

                            # 核验：项目 2026-12 已用精确 9.00，预留 0，2027-01 无错账，预警恰好 1 条
                            async with open_tenant_session(tenant.tenant_id, platform_session=ps) as ts:
                                dec_row = await ts.get(
                                    AiBudgetMonth, ("project", proj_id, datetime(2026, 12, 1, tzinfo=UTC).date())
                                )
                                jan_row = await ts.get(
                                    AiBudgetMonth, ("project", proj_id, datetime(2027, 1, 1, tzinfo=UTC).date())
                                )
                                assert dec_row is not None
                                assert dec_row.used_cost_cny == Decimal("9.000000")
                                assert dec_row.reserved_cost_cny == Decimal("0.000000")
                                assert dec_row.warned_at is not None
                                assert jan_row is None
                                notif_cnt = await ts.scalar(
                                    sa.select(sa.func.count())
                                    .select_from(Notification)
                                    .where(Notification.template_code == "ai.project_budget_warning")
                                )
                                assert notif_cnt == 1
                    finally:
                        await p_eng.dispose()

                asyncio.run(_verify_budget_primitives())

                # 4c) 真实多线程并发预留竞争：项目余额 1.00 元，4 个线程同时申请 0.60 元 -> 严格 1 成 3 拒
                barrier = threading.Barrier(4)
                race_results: list[str] = []
                race_lock = threading.Lock()

                def _concurrent_reserve(_idx: int) -> None:
                    async def _one() -> str:
                        eng = create_platform_engine(db_url)
                        fac = create_platform_session_factory(eng)
                        try:
                            async with (
                                fac() as ps,
                                open_tenant_session(tenant.tenant_id, platform_session=ps) as ts,
                            ):
                                await reserve_cny_budgets(
                                    ts,
                                    account_id=tenant.initial_admin_account_id,
                                    employee_id=admin_emp_id,
                                    run_id=uuid4(),
                                    project_ids=(proj_id,),
                                    estimated_cost_cny=Decimal("0.60"),
                                    now=datetime(2026, 12, 18, 12, 0, tzinfo=UTC),
                                )
                                await ts.commit()
                                return "ok"
                        except AppError as exc:
                            if exc.code is ErrorCode.PLAN_LIMIT_EXCEEDED:
                                return "blocked"
                            raise
                        finally:
                            await eng.dispose()

                    barrier.wait()
                    res = asyncio.run(_one())
                    with race_lock:
                        race_results.append(res)

                with ThreadPoolExecutor(max_workers=4) as pool:
                    list(pool.map(_concurrent_reserve, range(4)))
                assert race_results.count("ok") == 1
                assert race_results.count("blocked") == 3
        finally:
            t_engine.dispose()
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_bl039_bl040_visual_tier_grants_metadata_decoupling_and_code_explain_fix(
    platform_admin_url: str,
) -> None:
    """BL-039 & BL-040：可视化模型授权修复、提案元数据解耦、节点代码只读解释与受控报错修复。"""
    with temporary_platform_database(platform_admin_url) as (_, db_url):
        sample = asyncio.run(build_golden_sample(db_url))
        tenant = sample.tenants["A"]
        enc_key = generate_encryption_key()
        settings = _build_settings(db_url, enc_key=enc_key)
        model_id = asyncio.run(_seed_v8_priced_model_and_routes(db_url, enc_key=enc_key))
        t_url = make_url(db_url).set(database=tenant.database_name).render_as_string(hide_password=False)
        t_engine = create_engine(t_url, poolclass=NullPool)
        seen_wire: list[str] = []

        def _code_model_builder(_target: ResolvedModelTarget, _timeout: float) -> tuple[Model, None]:
            def _respond(msgs: list[ModelMessage], info: AgentInfo) -> ModelResponse:
                raw = repr(msgs)
                seen_wire.append(raw)
                if info.function_tools:
                    tname = info.function_tools[0].name
                    if tname == "analysis_draft_sql":
                        return ModelResponse(
                            parts=[ToolCallPart(tname, {"code": "SELECT F1, COUNT(*) FROM dataset GROUP BY F1"})]
                        )
                    return ModelResponse(parts=[ToolCallPart(tname, {})])
                if '"sql_explain"' in raw:
                    return ModelResponse(parts=[TextPart('{"intent":"sql_explain"}')])
                if '"sql_fix"' in raw:
                    return ModelResponse(parts=[TextPart('{"intent":"sql_fix"}')])
                return ModelResponse(parts=[TextPart('{"intent":"graph"}')])

            return _make_streaming_model(_respond), None

        app = create_app(settings=settings)
        set_ai_override(app, get_ai_inner_model_builder, _code_model_builder)

        try:
            with TestClient(app, base_url="https://testserver") as client:
                admin_hdr = _headers(
                    _login_tenant(
                        client,
                        username=tenant.initial_admin_username,
                        tenant_id=tenant.tenant_id,
                    )
                )
                _set_tenant_config(client, admin_hdr, ANALYSIS_MODEL_ACCESS_LEVELS_KEY, "none,schema,summary")

                # 1) BL-039：可视化模型授权接口读写 + 拒绝通配符 * 与超租户档位
                s0 = client.get("/api/v1/tenant/ai/settings", headers=admin_hdr)
                assert s0.status_code == 200, s0.text
                cfg_ver = int(s0.json()["config_version"])
                assert s0.json()["model_tier_grants_corrupted"] is False

                bad_wild = client.put(
                    "/api/v1/tenant/ai/model-tier-grants",
                    headers=admin_hdr,
                    json={"grants": {"*": "schema"}, "expected_config_version": cfg_ver},
                )
                assert bad_wild.status_code == 422

                bad_level = client.put(
                    "/api/v1/tenant/ai/model-tier-grants",
                    headers=admin_hdr,
                    json={"grants": {str(model_id): "detail"}, "expected_config_version": cfg_ver},
                )
                assert bad_level.status_code == 422

                ok_grant = client.put(
                    "/api/v1/tenant/ai/model-tier-grants",
                    headers=admin_hdr,
                    json={"grants": {str(model_id): "summary"}, "expected_config_version": cfg_ver},
                )
                assert ok_grant.status_code == 200, ok_grant.text
                assert ok_grant.json()["grants"] == {str(model_id): "summary"}
                assert ok_grant.json()["corrupted"] is False

                # 损坏租户库中的 analysis.model_tier_grants 后，settings 显式回报 corrupted=True，保存后自动修复
                with t_engine.begin() as conn:
                    conn.execute(
                        text("UPDATE tenant_config_overrides SET value_json = '\"{broken\"'::jsonb WHERE key = :k"),
                        {"k": ANALYSIS_MODEL_TIER_GRANTS_KEY},
                    )
                s_corrupt = client.get("/api/v1/tenant/ai/settings", headers=admin_hdr)
                assert s_corrupt.status_code == 200
                assert s_corrupt.json()["model_tier_grants_corrupted"] is True
                repair = client.put(
                    "/api/v1/tenant/ai/model-tier-grants",
                    headers=admin_hdr,
                    json={
                        "grants": {str(model_id): "summary"},
                        "expected_config_version": int(s_corrupt.json()["config_version"]),
                    },
                )
                assert repair.status_code == 200, repair.text
                assert repair.json()["corrupted"] is False

                # 2) BL-040 + BL-039：SQL 只读解释（零原码外发、零提案）与报错修复（封闭枚举/SHA-256/解耦）
                ds_r = client.post(
                    f"{ANALYSIS}/datasets",
                    headers=admin_hdr,
                    json={"name": "代码助手部门表", "definition": {"kind": "departments"}},
                )
                assert ds_r.status_code == 200, ds_r.text
                ds_id = ds_r.json()["id"]
                ds_ver = 1
                bad_sql_code = "SELECT name, COUNT(*) FROM wrong_tbl GROUP BY name"
                broken_draft = {
                    "canvas_id": None,
                    "version": None,
                    "dataset_versions": {ds_id: ds_ver},
                    "definition": {
                        "schema_version": 2,
                        "nodes": [
                            {"id": "n_ds", "type": "dataset", "config_version": 1, "config": {"dataset_id": ds_id}},
                            {
                                "id": "n_sql",
                                "type": "sql",
                                "label": "部门人数SQL",
                                "config_version": 1,
                                "config": {"sql": bad_sql_code, "code_source": "user"},
                            },
                        ],
                        "edges": [
                            {
                                "id": "e1",
                                "source": "n_ds",
                                "source_port": "output",
                                "target": "n_sql",
                                "target_port": "main",
                                "ordinal": 0,
                            }
                        ],
                    },
                }
                saved_draft = client.put(f"{ANALYSIS}/draft", headers=admin_hdr, json=broken_draft)
                assert saved_draft.status_code == 200, saved_draft.text
                draft_rev = saved_draft.json()["revision"]

                conv_id = client.post(CHAT, headers=admin_hdr, json={"canvas_id": None}).json()["conversation_id"]
                base_payload = {
                    "turn_id": str(uuid4()),
                    "workspace_id": str(uuid4()),
                    "revision": str(uuid4()),
                    "draft_revision": draft_rev,
                    "dataset_id": ds_id,
                    "anchor": "n_sql",
                    "anchor_port": "output",
                    "diagnostic_error_code": "sql_syntax_error",
                    "draft": broken_draft,
                }

                # 2a) 只读解释：返回本地 SQL 解释，绝不外发 wrong_tbl，绝不建提案
                seen_wire.clear()
                r_exp = client.post(
                    f"{CHAT}/{conv_id}/chat",
                    headers=admin_hdr,
                    json={"question": "解释当前 SQL 代码", "proposal": base_payload},
                )
                assert r_exp.status_code == 200, r_exp.text
                assert "部门人数SQL" in r_exp.text
                assert all("wrong_tbl" not in w for w in seen_wire)
                with t_engine.connect() as conn:
                    assert conn.execute(sa.select(sa.func.count()).select_from(AnalysisProposal)).scalar_one() == 0

                # 2b) 受控报错修复：外发封闭 error_code + operation_hints，元数据写入 analysis_metadata
                seen_wire.clear()
                fix_base = {**base_payload, "turn_id": str(uuid4())}
                r_fix = client.post(
                    f"{CHAT}/{conv_id}/chat",
                    headers=admin_hdr,
                    json={"question": "修复当前报错 SQL 代码", "proposal": fix_base},
                )
                assert r_fix.status_code == 200, r_fix.text
                assert any('"task":"fix"' in w or "'task': 'fix'" in w for w in seen_wire)
                assert all("wrong_tbl" not in w for w in seen_wire)
                with t_engine.connect() as conn:
                    prop_row = conn.execute(
                        sa.select(
                            AnalysisProposal.analysis_metadata,
                            AnalysisProposal.code_fingerprint,
                            AnalysisProposal.run_id,
                        )
                    ).one()
                    assert isinstance(prop_row[0], dict)
                    assert prop_row[0].get("used_model_id") == str(model_id)
                    assert prop_row[1] is not None
                    assert len(prop_row[1]) == 64
                    run_snap = conn.execute(sa.select(AiRun.usage_snapshot).where(AiRun.id == prop_row[2])).scalar_one()
                    assert not isinstance(run_snap, dict) or "analysis_metadata" not in run_snap

                # 2c) 客户端传入任意英文业务字串 diagnostic_error_code -> 立即 422 拒绝
                r_bad_diag = client.post(
                    f"{CHAT}/{conv_id}/chat",
                    headers=admin_hdr,
                    json={
                        "question": "修复当前报错 SQL 代码",
                        "proposal": {
                            **base_payload,
                            "turn_id": str(uuid4()),
                            "diagnostic_error_code": "secret_leak_xyz",
                        },
                    },
                )
                assert r_bad_diag.status_code == 422

                # 2d) 复杂自定义 CTE SQL 不可用封闭语义表达 -> 422 code_fix_custom_logic_unsupported，绝不覆写丢原意
                cte_draft = {
                    **broken_draft,
                    "definition": {
                        **broken_draft["definition"],
                        "nodes": [
                            broken_draft["definition"]["nodes"][0],
                            {
                                "id": "n_sql",
                                "type": "sql",
                                "config_version": 1,
                                "config": {
                                    "sql": (
                                        "WITH x AS (SELECT name FROM dataset) "
                                        "SELECT * FROM x JOIN dataset ON x.name = dataset.name"
                                    ),
                                    "code_source": "user",
                                },
                            },
                        ],
                    },
                }
                saved_cte = client.put(
                    f"{ANALYSIS}/draft", headers=admin_hdr, json={**cte_draft, "revision": draft_rev}
                )
                assert saved_cte.status_code == 200
                r_cte_fix = client.post(
                    f"{CHAT}/{conv_id}/chat",
                    headers=admin_hdr,
                    json={
                        "question": "修复当前报错 SQL 代码",
                        "proposal": {
                            **base_payload,
                            "turn_id": str(uuid4()),
                            "draft_revision": saved_cte.json()["revision"],
                            "draft": cte_draft,
                        },
                    },
                )
                assert r_cte_fix.status_code == 422
                assert (r_cte_fix.json().get("detail") or {}).get("reason") == "code_fix_custom_logic_unsupported"

                # 2e) 无 Python 开发权限的成员发起 python_fix -> 403 拦截
                _grant_role_perms(
                    t_engine,
                    tenant.roles["dept_manager"],
                    (ANALYSIS_CANVAS_READ, ANALYSIS_CANVAS_MANAGE, ANALYSIS_DATASET_READ, AI_ASSISTANT_USE),
                )
                wf_hdr = _headers(
                    _login_tenant(client, username=sample.accounts["王芳"].username, tenant_id=tenant.tenant_id)
                )
                wf_conv = client.post(CHAT, headers=wf_hdr, json={"canvas_id": None}).json()["conversation_id"]
                py_draft = {
                    "canvas_id": None,
                    "version": None,
                    "dataset_versions": {ds_id: ds_ver},
                    "definition": {
                        "schema_version": 2,
                        "nodes": [
                            {"id": "n_ds", "type": "dataset", "config_version": 1, "config": {"dataset_id": ds_id}},
                            {
                                "id": "n_py",
                                "type": "python",
                                "config_version": 1,
                                "config": {
                                    "code": (
                                        "def compute(df):\n"
                                        '    return df.with_columns(pl.col("name").alias("dept_copy"))'
                                    ),
                                    "code_source": "user",
                                    "groups": [],
                                },
                            },
                        ],
                        "edges": [
                            {
                                "id": "e1",
                                "source": "n_ds",
                                "source_port": "output",
                                "target": "n_py",
                                "target_port": "main",
                                "ordinal": 0,
                            }
                        ],
                    },
                }
                r_py_deny = client.post(
                    f"{CHAT}/{wf_conv}/chat",
                    headers=wf_hdr,
                    json={
                        "question": "修复当前报错 Python 代码",
                        "proposal": {
                            "turn_id": str(uuid4()),
                            "workspace_id": str(uuid4()),
                            "revision": str(uuid4()),
                            "dataset_id": ds_id,
                            "anchor": "n_py",
                            "anchor_port": "output",
                            "draft": py_draft,
                        },
                    },
                )
                assert r_py_deny.status_code == 403
        finally:
            t_engine.dispose()
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_bl043_model_access_records_cursor_sparse_same_timestamp_and_large_tenant(
    platform_admin_url: str,
) -> None:
    """BL-043：大租户 2,400+ 条记录有界扫描、同微秒多记录集群、稀疏可见跨批游标翻页不漏不重与单游标 422。"""
    with temporary_platform_database(platform_admin_url) as (_, db_url):
        sample = asyncio.run(build_golden_sample(db_url))
        tenant = sample.tenants["A"]
        enc_key = generate_encryption_key()
        settings = _build_settings(db_url, enc_key=enc_key)
        t_url = make_url(db_url).set(database=tenant.database_name).render_as_string(hide_password=False)
        t_engine = create_engine(t_url, poolclass=NullPool)
        app = create_app(settings=settings)

        try:
            with TestClient(app, base_url="https://testserver") as client:
                admin_hdr = _headers(
                    _login_tenant(
                        client,
                        username=tenant.initial_admin_username,
                        tenant_id=tenant.tenant_id,
                    )
                )
                ds_vis = client.post(
                    f"{ANALYSIS}/datasets",
                    headers=admin_hdr,
                    json={"name": "可见数据源", "definition": {"kind": "departments"}},
                ).json()["id"]
                ds_hid = client.post(
                    f"{ANALYSIS}/datasets",
                    headers=admin_hdr,
                    json={"name": "无权数据源", "definition": {"kind": "departments"}},
                ).json()["id"]

                # 给王芳仅授权 ds_vis，不授权 ds_hid，测试稀疏可见与同时间戳翻页
                _grant_role_perms(
                    t_engine,
                    tenant.roles["dept_manager"],
                    (ANALYSIS_CANVAS_READ, ANALYSIS_DATASET_READ),
                )
                with t_engine.connect() as conn:
                    admin_emp_id = conn.execute(
                        sa.select(Employee.id).where(Employee.account_id == tenant.initial_admin_account_id)
                    ).scalar_one()
                    wf_emp_id = conn.execute(
                        sa.select(Employee.id).where(Employee.account_id == sample.accounts["王芳"].account_id)
                    ).scalar_one()
                pv = client.get(f"{ANALYSIS}/datasets/{ds_vis}/policies", headers=admin_hdr).json()["version"]
                assert (
                    client.put(
                        f"{ANALYSIS}/datasets/{ds_vis}/policies",
                        headers=admin_hdr,
                        json={
                            "version": pv,
                            "policies": [
                                {
                                    "project_id": None,
                                    "grantee_type": "employee",
                                    "grantee_id": str(admin_emp_id),
                                    "effect": "allow",
                                    "row_scope_mode": "department_domain",
                                    "row_scope_config": {},
                                    "field_policies": {},
                                    "allowed_operations": ["read"],
                                    "model_access_level": "schema",
                                },
                                {
                                    "project_id": None,
                                    "grantee_type": "employee",
                                    "grantee_id": str(wf_emp_id),
                                    "effect": "allow",
                                    "row_scope_mode": "department_domain",
                                    "row_scope_config": {},
                                    "field_policies": {},
                                    "allowed_operations": ["read"],
                                    "model_access_level": "schema",
                                },
                            ],
                        },
                    ).status_code
                    == 200
                )
                # ds_hid 显式只授予管理员，禁止王芳读取（验证稀疏可见过滤零泄 ds_hid）
                pv_hid = client.get(f"{ANALYSIS}/datasets/{ds_hid}/policies", headers=admin_hdr).json()["version"]
                assert (
                    client.put(
                        f"{ANALYSIS}/datasets/{ds_hid}/policies",
                        headers=admin_hdr,
                        json={
                            "version": pv_hid,
                            "policies": [
                                {
                                    "project_id": None,
                                    "grantee_type": "employee",
                                    "grantee_id": str(admin_emp_id),
                                    "effect": "allow",
                                    "row_scope_mode": "department_domain",
                                    "row_scope_config": {},
                                    "field_policies": {},
                                    "allowed_operations": ["read"],
                                    "model_access_level": "schema",
                                }
                            ],
                        },
                    ).status_code
                    == 200
                )

                base_ts = datetime(2026, 12, 18, 9, 0, 0, tzinfo=UTC)
                same_ts = datetime(2026, 12, 18, 10, 0, 0, tzinfo=UTC)
                # A) 2,300 条管理员可见记录（用于大租户有界计数与性能验证）
                bulk_rows: list[dict[str, Any]] = [
                    {
                        "run_id": uuid4(),
                        "scene": "analysis_chat",
                        "access_scope": "analysis_chat",
                        "canvas_id": None,
                        "task_id": None,
                        "conversation_id": None,
                        "account_id": tenant.initial_admin_account_id,
                        "employee_id": admin_emp_id,
                        "attempt": "primary",
                        "request_no": 1,
                        "provider_code": "deepseek",
                        "model_id": None,
                        "model_name": "deepseek-chat",
                        "key_source": "platform",
                        "effective_model_access_level": "schema",
                        "source_ids": [f"dataset:{ds_vis}"],
                        "payload_bytes": 120,
                        "catalog_count": 1,
                        "group_count": 0,
                        "sample_row_count": 0,
                        "input_tokens": 100,
                        "output_tokens": 50,
                        "cost_cny": Decimal("0.001000"),
                        "latency_ms": 50,
                        "dispatched_to_provider": True,
                        "outcome": "ok",
                        "recheck_result": "passed",
                        "denied_reason": None,
                        "created_at": base_ts + timedelta(seconds=i),
                    }
                    for i in range(2300)
                ]
                # B) 王芳本人记录：500 条无权 source_ids 穿插 5 条可见（跨 200 批边界），再加同微秒 7 可见 + 3 无权
                wf_expected_sparse_and_cluster = 0
                for j in range(510):
                    is_vis = j in (50, 210, 350, 420, 505)
                    if is_vis:
                        wf_expected_sparse_and_cluster += 1
                    bulk_rows.append(
                        {
                            "run_id": uuid4(),
                            "scene": "analysis_chat",
                            "access_scope": "analysis_chat",
                            "canvas_id": None,
                            "task_id": None,
                            "conversation_id": None,
                            "account_id": sample.accounts["王芳"].account_id,
                            "employee_id": wf_emp_id,
                            "attempt": "primary",
                            "request_no": 1,
                            "provider_code": "deepseek",
                            "model_id": None,
                            "model_name": "deepseek-chat",
                            "key_source": "platform",
                            "effective_model_access_level": "schema",
                            "source_ids": [f"dataset:{ds_vis if is_vis else ds_hid}"],
                            "payload_bytes": 100,
                            "catalog_count": 1,
                            "group_count": 0,
                            "sample_row_count": 0,
                            "input_tokens": 50,
                            "output_tokens": 20,
                            "cost_cny": Decimal("0.000500"),
                            "latency_ms": 30,
                            "dispatched_to_provider": True,
                            "outcome": "ok",
                            "recheck_result": "passed",
                            "denied_reason": None,
                            "created_at": base_ts + timedelta(seconds=j),
                        }
                    )
                for k in range(10):
                    is_vis = k not in (2, 5, 8)
                    if is_vis:
                        wf_expected_sparse_and_cluster += 1
                    bulk_rows.append(
                        {
                            "run_id": uuid4(),
                            "scene": "analysis_chat",
                            "access_scope": "analysis_chat",
                            "canvas_id": None,
                            "task_id": None,
                            "conversation_id": None,
                            "account_id": sample.accounts["王芳"].account_id,
                            "employee_id": wf_emp_id,
                            "attempt": "primary",
                            "request_no": 1,
                            "provider_code": "deepseek",
                            "model_id": None,
                            "model_name": "deepseek-chat",
                            "key_source": "platform",
                            "effective_model_access_level": "schema",
                            "source_ids": [f"dataset:{ds_vis if is_vis else ds_hid}"],
                            "payload_bytes": 100,
                            "catalog_count": 1,
                            "group_count": 0,
                            "sample_row_count": 0,
                            "input_tokens": 50,
                            "output_tokens": 20,
                            "cost_cny": Decimal("0.000500"),
                            "latency_ms": 30,
                            "dispatched_to_provider": True,
                            "outcome": "ok",
                            "recheck_result": "passed",
                            "denied_reason": None,
                            "created_at": same_ts,
                        }
                    )
                with t_engine.begin() as conn:
                    conn.execute(sa.insert(AnalysisModelAccessRecord), bulk_rows)

                # 1) 管理员 2,300 条有界扫描：在 2,000 处截停，total_is_estimated=True, has_more=True 且亚秒返回
                t_start = time.perf_counter()
                r_large = client.get(f"{ANALYSIS}/model-access-records?page=1&page_size=20", headers=admin_hdr)
                elapsed = time.perf_counter() - t_start
                assert r_large.status_code == 200, r_large.text
                body_large = r_large.json()
                assert len(body_large["items"]) == 20
                assert body_large["total"] == 2000
                assert body_large["total_is_estimated"] is True
                assert body_large["has_more"] is True
                assert body_large["next_cursor_created_at"] is not None
                assert body_large["next_cursor_id"] is not None
                assert elapsed < 3.0

                # 2) 单游标参数缺失另一半 -> 422 invalid_cursor_pair
                r_bad_cursor = client.get(
                    f"{ANALYSIS}/model-access-records?cursor_id={body_large['next_cursor_id']}",
                    headers=admin_hdr,
                )
                assert r_bad_cursor.status_code == 422

                # 3) 王芳稀疏可见 + 同微秒 7 条集群：page_size=2 全程游标翻页 -> 精确 12 条、严格降序、零漏重
                wf_hdr = _headers(
                    _login_tenant(client, username=sample.accounts["王芳"].username, tenant_id=tenant.tenant_id)
                )
                collected_ids: list[int] = []
                cur_ts: str | None = None
                cur_id: int | None = None
                for _ in range(20):
                    params: dict[str, Any] = {"page_size": 2}
                    if cur_ts is not None and cur_id is not None:
                        params["cursor_created_at"] = cur_ts
                        params["cursor_id"] = cur_id
                    r_pg = client.get(f"{ANALYSIS}/model-access-records", headers=wf_hdr, params=params)
                    assert r_pg.status_code == 200, r_pg.text
                    pg_data = r_pg.json()
                    for item in pg_data["items"]:
                        assert f"dataset:{ds_hid}" not in item["source_ids"]
                        collected_ids.append(int(item["id"]))
                    if not pg_data["has_more"]:
                        break
                    cur_ts = pg_data["next_cursor_created_at"]
                    cur_id = pg_data["next_cursor_id"]
                    assert cur_ts is not None
                    assert cur_id is not None

                assert len(collected_ids) == wf_expected_sparse_and_cluster == 12
                assert len(set(collected_ids)) == 12
                assert collected_ids == sorted(collected_ids, reverse=True)
        finally:
            t_engine.dispose()
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_bl046_bl049_bl059_bl041_draft_slots_archived_audit_provenance_and_corrupted_tasks(
    platform_admin_url: str,
) -> None:
    """BL-046/049/059/041：分项目草稿槽、归档禁预览、单次审计、只读丢弃、缺 provenance 422 与损坏任务隔离。"""
    with temporary_platform_database(platform_admin_url) as (_, db_url):
        sample = asyncio.run(build_golden_sample(db_url))
        tenant = sample.tenants["A"]
        enc_key = generate_encryption_key()
        settings = _build_settings(db_url, enc_key=enc_key)
        model_id = asyncio.run(_seed_v8_priced_model_and_routes(db_url, enc_key=enc_key))
        t_url = make_url(db_url).set(database=tenant.database_name).render_as_string(hide_password=False)
        t_engine = create_engine(t_url, poolclass=NullPool)
        app = create_app(settings=settings)

        try:
            with TestClient(app, base_url="https://testserver") as client:
                admin_hdr = _headers(
                    _login_tenant(
                        client,
                        username=tenant.initial_admin_username,
                        tenant_id=tenant.tenant_id,
                    )
                )
                set_tenant_model_tier_grants(client, admin_hdr, {model_id: "summary"})
                proj_a = client.post(f"{ANALYSIS}/projects", headers=admin_hdr, json={"name": "草稿项目A"}).json()
                proj_b = client.post(f"{ANALYSIS}/projects", headers=admin_hdr, json={"name": "草稿项目B"}).json()
                ds_r = client.post(
                    f"{ANALYSIS}/datasets",
                    headers=admin_hdr,
                    json={"name": "通用部门表", "definition": {"kind": "departments"}},
                ).json()
                ds_id, ds_ver = ds_r["id"], 1

                def _make_draft(pid: str | None, label: str, rev: str | None = None) -> dict[str, Any]:
                    body: dict[str, Any] = {
                        "canvas_id": None,
                        "version": None,
                        "project_id": pid,
                        "dataset_versions": {ds_id: ds_ver},
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "n1",
                                    "type": "dataset",
                                    "label": label,
                                    "config_version": 1,
                                    "config": {"dataset_id": ds_id},
                                }
                            ],
                            "edges": [],
                        },
                    }
                    if rev is not None:
                        body["revision"] = rev
                    return body

                # 1) BL-046：按 project_id 分槽保存新画布草稿（项目A / 项目B / 独立区 互不覆盖）
                r_a1 = client.put(f"{ANALYSIS}/draft", headers=admin_hdr, json=_make_draft(proj_a["id"], "A槽1"))
                assert r_a1.status_code == 200, r_a1.text
                rev_a1 = r_a1.json()["revision"]
                r_b1 = client.put(f"{ANALYSIS}/draft", headers=admin_hdr, json=_make_draft(proj_b["id"], "B槽1"))
                assert r_b1.status_code == 200, r_b1.text
                r_none = client.put(f"{ANALYSIS}/draft", headers=admin_hdr, json=_make_draft(None, "独立槽1"))
                assert r_none.status_code == 200, r_none.text

                assert (
                    client.get(f"{ANALYSIS}/draft?project_id={proj_a['id']}", headers=admin_hdr).json()["draft"][
                        "definition"
                    ]["nodes"][0]["label"]
                    == "A槽1"
                )
                assert (
                    client.get(f"{ANALYSIS}/draft?project_id={proj_b['id']}", headers=admin_hdr).json()["draft"][
                        "definition"
                    ]["nodes"][0]["label"]
                    == "B槽1"
                )
                assert (
                    client.get(f"{ANALYSIS}/draft", headers=admin_hdr).json()["draft"]["definition"]["nodes"][0][
                        "label"
                    ]
                    == "独立槽1"
                )

                # 2) BL-059：同一草稿连续自动保存 3 次修订，ANALYSIS_DRAFT_WRITE 审计仅首次创建记 1 次
                with t_engine.connect() as conn:
                    audit_before = conn.execute(
                        text("SELECT COUNT(*) FROM tenant_audit_events WHERE action = 'analysis_draft.write'")
                    ).scalar_one()
                rev_cur = rev_a1
                for step_i in range(3):
                    r_up = client.put(
                        f"{ANALYSIS}/draft",
                        headers=admin_hdr,
                        json=_make_draft(proj_a["id"], f"A槽更新{step_i}", rev=rev_cur),
                    )
                    assert r_up.status_code == 200, r_up.text
                    rev_cur = r_up.json()["revision"]
                with t_engine.connect() as conn:
                    audit_after = conn.execute(
                        text("SELECT COUNT(*) FROM tenant_audit_events WHERE action = 'analysis_draft.write'")
                    ).scalar_one()
                assert audit_after == audit_before

                # 3) BL-046：归档项目B后，新建未保存草稿的 validate 与 preview 均 403 project_archived 拒绝
                arc_r = client.patch(
                    f"{ANALYSIS}/projects/{proj_b['id']}",
                    headers=admin_hdr,
                    json={"status": "archived", "version": int(proj_b["version"])},
                )
                assert arc_r.status_code == 200, arc_r.text
                r_val_arc = client.post(
                    f"{ANALYSIS}/draft/validate",
                    headers=admin_hdr,
                    json=_make_draft(proj_b["id"], "归档试探"),
                )
                assert r_val_arc.status_code == 403
                assert (r_val_arc.json().get("detail") or {}).get("reason") == "project_archived"

                # 4) BL-059：被降权为只读的成员仍可看到 unavailable=True + revision 并一键丢弃残留个人草稿
                _grant_role_perms(
                    t_engine,
                    tenant.roles["dept_manager"],
                    (ANALYSIS_CANVAS_READ, ANALYSIS_CANVAS_MANAGE, ANALYSIS_DATASET_READ, "org:department:read"),
                )
                with t_engine.connect() as conn:
                    admin_emp_id_46 = conn.execute(
                        sa.select(Employee.id).where(Employee.account_id == tenant.initial_admin_account_id)
                    ).scalar_one()
                    wf_emp_id_46 = conn.execute(
                        sa.select(Employee.id).where(Employee.account_id == sample.accounts["王芳"].account_id)
                    ).scalar_one()
                pv_46 = client.get(f"{ANALYSIS}/datasets/{ds_id}/policies", headers=admin_hdr).json()["version"]
                assert (
                    client.put(
                        f"{ANALYSIS}/datasets/{ds_id}/policies",
                        headers=admin_hdr,
                        json={
                            "version": pv_46,
                            "policies": [
                                {
                                    "project_id": None,
                                    "grantee_type": "employee",
                                    "grantee_id": str(admin_emp_id_46),
                                    "effect": "allow",
                                    "row_scope_mode": "department_domain",
                                    "row_scope_config": {},
                                    "field_policies": {},
                                    "allowed_operations": ["read", "run", "edit", "code"],
                                    "model_access_level": "schema",
                                },
                                {
                                    "project_id": None,
                                    "grantee_type": "employee",
                                    "grantee_id": str(wf_emp_id_46),
                                    "effect": "allow",
                                    "row_scope_mode": "department_domain",
                                    "row_scope_config": {},
                                    "field_policies": {},
                                    "allowed_operations": ["read", "run", "edit"],
                                    "model_access_level": "schema",
                                },
                            ],
                        },
                    ).status_code
                    == 200
                )
                ds_ver = pv_46 + 1
                wf_hdr = _headers(
                    _login_tenant(client, username=sample.accounts["王芳"].username, tenant_id=tenant.tenant_id)
                )
                wf_draft = client.put(f"{ANALYSIS}/draft", headers=wf_hdr, json=_make_draft(None, "王芳草稿"))
                assert wf_draft.status_code == 200, wf_draft.text
                wf_rev = wf_draft.json()["revision"]
                # 撤销王芳管理权，仅保留读权并递增 policy_version 刷新权限快照
                with t_engine.begin() as conn:
                    conn.execute(
                        text("DELETE FROM role_permissions WHERE role_id = :role AND permission_code = :code"),
                        {"role": tenant.roles["dept_manager"], "code": ANALYSIS_CANVAS_MANAGE},
                    )
                    conn.execute(text("UPDATE policy_version SET version = version + 1"))
                wf_get = client.get(f"{ANALYSIS}/draft", headers=wf_hdr)
                assert wf_get.status_code == 200
                assert wf_get.json()["unavailable"] is True
                assert wf_get.json()["revision"] == wf_rev
                wf_del = client.delete(f"{ANALYSIS}/draft?revision={wf_rev}", headers=wf_hdr)
                assert wf_del.status_code == 200, wf_del.text
                assert client.get(f"{ANALYSIS}/draft", headers=wf_hdr).json()["revision"] is None

                # 5) BL-049：已保存 Python 节点缺失 python_provenance 时再次保存返回稳定 422 而非 500 KeyError
                py_canvas_payload = {
                    "name": "Python来源回归画布",
                    "definition": {
                        "schema_version": 2,
                        "nodes": [
                            {"id": "n_ds", "type": "dataset", "config_version": 1, "config": {"dataset_id": ds_id}},
                            {
                                "id": "n_agg",
                                "type": "aggregate",
                                "config_version": 1,
                                "config": {
                                    "groups": ["name"],
                                    "measures": [{"op": "count", "alias": "dept_cnt"}],
                                },
                            },
                            {
                                "id": "n_py",
                                "type": "python",
                                "config_version": 1,
                                "config": {
                                    "code": (
                                        "def compute(df):\n"
                                        '    return df.with_columns((pl.col("dept_cnt") * 2).alias("dept_cnt_x2"))'
                                    ),
                                    "code_source": "user",
                                    "groups": [],
                                },
                            },
                        ],
                        "edges": [
                            {
                                "id": "e1",
                                "source": "n_ds",
                                "source_port": "output",
                                "target": "n_agg",
                                "target_port": "main",
                                "ordinal": 0,
                            },
                            {
                                "id": "e2",
                                "source": "n_agg",
                                "source_port": "output",
                                "target": "n_py",
                                "target_port": "main",
                                "ordinal": 0,
                            },
                        ],
                    },
                }
                py_cv = client.post(f"{ANALYSIS}/canvases", headers=admin_hdr, json=py_canvas_payload)
                assert py_cv.status_code == 200, py_cv.text
                py_cid = UUID(py_cv.json()["id"])
                with t_engine.begin() as conn:
                    conn.execute(
                        sa.update(AnalysisCanvas).where(AnalysisCanvas.id == py_cid).values(python_provenance={})
                    )
                resave = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=admin_hdr,
                    json={**py_canvas_payload, "id": str(py_cid), "version": 1},
                )
                assert resave.status_code == 422, resave.text
                assert (resave.json().get("detail") or {}).get("reason") == "python_provenance_missing"

                # 6) BL-046：导出列表响应包含 has_more 与 truncated 布尔契约字段
                exp_list = client.get(f"{ANALYSIS}/exports", headers=admin_hdr)
                assert exp_list.status_code == 200
                assert exp_list.json()["has_more"] is False
                assert exp_list.json()["truncated"] is False

                # 7) BL-041：自主探索任务列表隔离损坏 working_plan_json 行，不拖垮正常任务
                ok_cv = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=admin_hdr,
                    json={
                        "name": "正常探索画布",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {"id": "n_ds", "type": "dataset", "config_version": 1, "config": {"dataset_id": ds_id}}
                            ],
                            "edges": [],
                        },
                    },
                )
                assert ok_cv.status_code == 200
                ok_cid = UUID(ok_cv.json()["id"])
                t_good = client.post(
                    f"{ANALYSIS}/autonomous/tasks",
                    headers=admin_hdr,
                    json={"canvas_id": str(ok_cid), "goal": "探索部门结构", "max_steps": 2},
                )
                assert t_good.status_code == 200
                t_bad = client.post(
                    f"{ANALYSIS}/autonomous/tasks",
                    headers=admin_hdr,
                    json={"canvas_id": str(ok_cid), "goal": "损坏测试任务", "max_steps": 2},
                )
                assert t_bad.status_code == 200
                with t_engine.begin() as conn:
                    conn.execute(
                        sa.update(AnalysisAutonomousTask)
                        .where(AnalysisAutonomousTask.id == UUID(t_bad.json()["id"]))
                        .values(working_plan_json={"broken": True})
                    )
                t_list = client.get(f"{ANALYSIS}/autonomous/tasks", headers=admin_hdr)
                assert t_list.status_code == 200, t_list.text
                returned_tids = [item["id"] for item in t_list.json()["items"]]
                assert t_good.json()["id"] in returned_tids
                assert t_bad.json()["id"] not in returned_tids
        finally:
            t_engine.dispose()
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_bl050_automated_tenant_cold_backup_restore_and_comment_verification(
    platform_admin_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """BL-050：真实 pg_dump -> scripts.restore_tenant_db 建库恢复、自动补写 COMMENT ON DATABASE 并三重核验通过。"""
    pg_dump_bin = next(
        (
            cand
            for cand in (
                "/opt/homebrew/opt/postgresql@18/bin/pg_dump",
                "/usr/local/opt/postgresql@18/bin/pg_dump",
                shutil.which("pg_dump") or "",
            )
            if cand and Path(cand).is_file()
        ),
        None,
    )
    assert pg_dump_bin is not None, "本机缺少 pg_dump 可执行文件"

    with temporary_platform_database(platform_admin_url) as (_, db_url):
        sample = asyncio.run(build_golden_sample(db_url))
        tenant = sample.tenants["A"]
        target_db = f"zghmvp_b9_restore_{uuid4().hex[:10]}"
        dump_path = tmp_path / f"{tenant.database_name}.sql"
        admin_parsed = make_url(platform_admin_url)
        src_parsed = make_url(db_url).set(database=tenant.database_name)

        try:
            env = {"PATH": "/opt/homebrew/opt/postgresql@18/bin:/usr/local/bin:/usr/bin:/bin"}
            if src_parsed.password:
                env["PGPASSWORD"] = src_parsed.password
            dump_proc = subprocess.run(
                [
                    pg_dump_bin,
                    "--format=plain",
                    "--no-owner",
                    "--no-privileges",
                    "-h",
                    src_parsed.host or "127.0.0.1",
                    "-p",
                    str(src_parsed.port or 5432),
                    "-U",
                    src_parsed.username or "postgres",
                    "-d",
                    tenant.database_name,
                    "-f",
                    str(dump_path),
                ],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            assert dump_proc.returncode == 0, dump_proc.stderr

            monkeypatch.setenv("PG_ADMIN_URL", platform_admin_url)
            out_buf = io.StringIO()
            err_buf = io.StringIO()
            rc = restore_tenant_db.main(
                [
                    "--tenant-id",
                    str(tenant.tenant_id),
                    "--target-db",
                    target_db,
                    "--dump-file",
                    str(dump_path),
                ],
                stdout=out_buf,
                stderr=err_buf,
            )
            assert rc == 0, err_buf.getvalue()
            summary = json.loads(out_buf.getvalue())
            assert summary["ok"] is True
            assert summary["database_comment"] == tenant_identity_marker(tenant.tenant_id)
            assert summary["database_comment_verified"] is True
            assert summary["tenant_meta_verified"] is True
            assert summary["alembic_head_verified"] is True

            import psycopg

            with psycopg.connect(to_psycopg_dsn(admin_parsed), autocommit=True) as conn:
                exists, comment = lookup_database_and_comment(conn, target_db)
                assert exists is True
                assert comment == tenant_identity_marker(tenant.tenant_id)

            # 反例 1：拒绝管理库/平台库作为目标
            err_admin = io.StringIO()
            assert (
                restore_tenant_db.main(
                    [
                        "--tenant-id",
                        str(tenant.tenant_id),
                        "--target-db",
                        admin_parsed.database or "postgres",
                        "--dump-file",
                        str(dump_path),
                        "--no-create-db",
                    ],
                    stdout=io.StringIO(),
                    stderr=err_admin,
                )
                == 1
            )

            # 反例 2：--no-create-db 拒绝已绑定注释的既有库（target_db）与非空无注释库
            err_bound = io.StringIO()
            assert (
                restore_tenant_db.main(
                    [
                        "--tenant-id",
                        str(tenant.tenant_id),
                        "--target-db",
                        target_db,
                        "--dump-file",
                        str(dump_path),
                        "--no-create-db",
                    ],
                    stdout=io.StringIO(),
                    stderr=err_bound,
                )
                == 1
            )
            assert "已绑定" in err_bound.getvalue()

            nonempty_db = f"zghmvp_b9_nonempty_{uuid4().hex[:8]}"
            wrong_tenant_db = f"zghmvp_b9_wrong_{uuid4().hex[:8]}"
            try:
                from psycopg import sql as pg_sql

                with psycopg.connect(to_psycopg_dsn(admin_parsed), autocommit=True) as conn, conn.cursor() as cur:
                    cur.execute(pg_sql.SQL("CREATE DATABASE {} ENCODING 'UTF8'").format(pg_sql.Identifier(nonempty_db)))
                nonempty_url = admin_parsed.set(database=nonempty_db)
                with psycopg.connect(to_psycopg_dsn(nonempty_url), autocommit=True) as conn, conn.cursor() as cur:
                    cur.execute("CREATE TABLE keep_me (id int PRIMARY KEY)")
                err_nonempty = io.StringIO()
                assert (
                    restore_tenant_db.main(
                        [
                            "--tenant-id",
                            str(tenant.tenant_id),
                            "--target-db",
                            nonempty_db,
                            "--dump-file",
                            str(dump_path),
                            "--no-create-db",
                        ],
                        stdout=io.StringIO(),
                        stderr=err_nonempty,
                    )
                    == 1
                )
                assert "非空" in err_nonempty.getvalue()

                # 反例 3：含 \connect 或 CREATE DATABASE 的不可信备份在执行 psql 前即拒绝
                bad_dump = tmp_path / "untrusted.sql"
                bad_dump.write_text("\\connect postgres\nCREATE DATABASE evil;\n", encoding="utf-8")
                err_bad_dump = io.StringIO()
                assert (
                    restore_tenant_db.main(
                        [
                            "--tenant-id",
                            str(tenant.tenant_id),
                            "--target-db",
                            wrong_tenant_db,
                            "--dump-file",
                            str(bad_dump),
                        ],
                        stdout=io.StringIO(),
                        stderr=err_bad_dump,
                    )
                    == 1
                )
                assert "切库" in err_bad_dump.getvalue()

                # 反例 4：传入错误 --tenant-id 时须在写 COMMENT 前失败，库注释保持 None（绝不误标可用）
                err_wrong_tid = io.StringIO()
                assert (
                    restore_tenant_db.main(
                        [
                            "--tenant-id",
                            str(uuid4()),
                            "--target-db",
                            wrong_tenant_db,
                            "--dump-file",
                            str(dump_path),
                        ],
                        stdout=io.StringIO(),
                        stderr=err_wrong_tid,
                    )
                    == 1
                )
                assert "不匹配" in err_wrong_tid.getvalue()
                with psycopg.connect(to_psycopg_dsn(admin_parsed), autocommit=True) as conn:
                    wt_exists, wt_comment = lookup_database_and_comment(conn, wrong_tenant_db)
                    assert wt_exists is True
                    assert wt_comment is None
            finally:
                with psycopg.connect(to_psycopg_dsn(admin_parsed), autocommit=True) as conn:
                    drop_database_force(conn, nonempty_db)
                    drop_database_force(conn, wrong_tenant_db)
        finally:
            import psycopg

            with psycopg.connect(to_psycopg_dsn(admin_parsed), autocommit=True) as conn:
                drop_database_force(conn, target_db)
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_ade912340027_downgrade_refuses_lossy_multi_project_draft_deletion(
    platform_admin_url: str,
) -> None:
    """迁移 ade912340027 降级守卫：存在多项目新建画布草稿时显式拒绝降级且严禁删除任何草稿行。"""
    from alembic import command

    from app.tenancy.schema_version import load_alembic_config

    with temporary_platform_database(platform_admin_url) as (_, db_url):
        sample = asyncio.run(build_golden_sample(db_url))
        tenant = sample.tenants["A"]
        t_url = make_url(db_url).set(database=tenant.database_name).render_as_string(hide_password=False)
        t_engine = create_engine(t_url, poolclass=NullPool)
        try:
            with t_engine.begin() as conn:
                emp_id = conn.execute(
                    sa.select(Employee.id).where(Employee.account_id == tenant.initial_admin_account_id)
                ).scalar_one()
                pid_a = uuid4()
                pid_b = uuid4()
                conn.execute(
                    sa.insert(AnalysisProject),
                    [
                        {"id": pid_a, "name": "降级守卫A", "owner_employee_id": emp_id},
                        {"id": pid_b, "name": "降级守卫B", "owner_employee_id": emp_id},
                    ],
                )
                draft_content = json.dumps(
                    {
                        "canvas_id": None,
                        "version": None,
                        "dataset_versions": {},
                        "definition": {"schema_version": 2, "nodes": [], "edges": []},
                    }
                )
                conn.execute(
                    text(
                        "INSERT INTO analysis_drafts "
                        "(account_id, employee_id, canvas_id, project_id, content, revision) "
                        "VALUES (:acct, :emp, NULL, :pa, CAST(:c AS jsonb), :r1), "
                        "(:acct, :emp, NULL, :pb, CAST(:c AS jsonb), :r2)"
                    ),
                    {
                        "acct": tenant.initial_admin_account_id,
                        "emp": emp_id,
                        "pa": pid_a,
                        "pb": pid_b,
                        "c": draft_content,
                        "r1": uuid4(),
                        "r2": uuid4(),
                    },
                )

            cfg = load_alembic_config(ini_section="tenant")
            with t_engine.connect() as conn:
                cfg.attributes["connection"] = conn
                with pytest.raises(RuntimeError, match="无法无损降级 ade912340027"):
                    command.downgrade(cfg, "ade912340026")

            # 两条草稿均完好无损，绝未被擅删
            with t_engine.connect() as conn:
                remaining = conn.execute(
                    text("SELECT COUNT(*) FROM analysis_drafts WHERE canvas_id IS NULL")
                ).scalar_one()
                assert remaining == 2
        finally:
            t_engine.dispose()
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))
