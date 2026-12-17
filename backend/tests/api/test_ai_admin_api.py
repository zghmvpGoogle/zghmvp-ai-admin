"""AI 管理集成测试（A6）：平台 9 + 租户 7 共 16 个 AI 管理接口、加密与脱敏、引用拦截、安全测试连接限流与用量隔离。"""

from __future__ import annotations

import asyncio
import secrets
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

import httpx2 as httpx
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select

from app.ai.quota import shanghai_month_start, shanghai_now_date
from app.core.ai_deps import get_ai_http_transport
from app.core.errors import ErrorCode
from app.core.secret_box import generate_encryption_key
from app.core.security import hash_password
from app.core.settings import AppEnv, FileDeliveryMode, Settings
from app.db.ai_enums import AiKeySource, AiProviderCode, AiScene
from app.db.platform.accounts import PlatformAccount, PlatformAdmin, PlatformAdminStatus
from app.db.platform.ai import AiProvider, AiQuotaMonth, AiUsageDaily
from app.db.platform.audit import AuditAction, PlatformAuditLog
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.tenant.ai import AiTenantKey
from app.db.tenant.audit import TenantAuditEvent
from app.main import create_app
from app.tenancy import TenantEnginePool, open_tenant_session
from tests.ai_overrides import set_ai_override
from tests.conftest import require_test_pg_admin_url, temporary_platform_database
from tests.fixtures.permission_matrix_sample import (
    GOLDEN_ACCOUNT_PASSWORD,
    build_golden_sample,
    cleanup_golden_sample,
)


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "X-Requested-With": "XMLHttpRequest"}


def _build_settings(db_url: str, storage_root: Path, *, app_env: AppEnv = AppEnv.TEST) -> Settings:
    return Settings(
        app_env=app_env,
        platform_database_url=SecretStr(db_url),
        token_signing_key=SecretStr(secrets.token_hex(32)),
        file_storage_root=storage_root,
        file_delivery_mode=FileDeliveryMode.DIRECT,
        config_encryption_key=SecretStr(generate_encryption_key()),
    )


def _login_platform(client: TestClient, *, username: str, password: str) -> str:
    client.cookies.clear()
    r = client.post("/api/v1/session/login", json={"login": username, "password": password})
    assert r.status_code == 200, r.text
    pending = str(r.json()["access_token"])
    r_enter = client.post("/api/v1/session/platform", headers=_auth(pending))
    assert r_enter.status_code == 200, r_enter.text
    return str(r_enter.json()["access_token"])


def _login_tenant(client: TestClient, *, username: str, password: str, tenant_id: UUID) -> str:
    client.cookies.clear()
    r = client.post("/api/v1/session/login", json={"login": username, "password": password})
    assert r.status_code == 200, r.text
    pending = str(r.json()["access_token"])
    r_enter = client.post("/api/v1/session/tenant", headers=_auth(pending), json={"tenant_id": str(tenant_id)})
    assert r_enter.status_code == 200, r_enter.text
    return str(r_enter.json()["access_token"])


async def _create_platform_admin(db_url: str, *, username: str, password: str) -> UUID:
    engine = create_platform_engine(db_url)
    factory = create_platform_session_factory(engine)
    try:
        async with factory() as sess, sess.begin():
            acc = PlatformAccount(
                id=uuid4(),
                username=username,
                display_name="平台AI管理员",
                email=f"{username}@example.com",
                password_hash=hash_password(password),
                password_change_required=False,
            )
            sess.add(acc)
            await sess.flush()
            sess.add(PlatformAdmin(account_id=acc.id, status=PlatformAdminStatus.ENABLED))
            return acc.id
    finally:
        await engine.dispose()


def test_a6_platform_and_tenant_16_ai_admin_apis(tmp_path: Path) -> None:
    """完整验证 9 个平台 AI 管理接口 + 7 个租户 AI 管理接口的全部契约、边界、引用拦截、测试连接限流与用量隔离。"""
    storage_root = (tmp_path / "storage").resolve()
    storage_root.mkdir(parents=True, exist_ok=True)
    raw_admin_url = require_test_pg_admin_url()

    with temporary_platform_database(raw_admin_url) as (_db_name, db_url):
        sample = asyncio.run(build_golden_sample(db_url))
        try:
            platform_user = "s6_platform_admin"
            platform_pwd = GOLDEN_ACCOUNT_PASSWORD
            asyncio.run(_create_platform_admin(db_url, username=platform_user, password=platform_pwd))

            tenant_a = sample.tenants["A"]
            tenant_b = sample.tenants["B"]

            app = create_app(settings=_build_settings(db_url, storage_root, app_env=AppEnv.TEST))
            with TestClient(app) as client:
                p_token = _login_platform(client, username=platform_user, password=platform_pwd)

                # 1) 平台供应商列表：非开发环境不返回 dev_local
                r_list = client.get("/api/v1/platform/ai/providers", headers=_auth(p_token))
                assert r_list.status_code == 200, r_list.text
                provider_codes = [item["provider_code"] for item in r_list.json()["items"]]
                assert provider_codes == ["deepseek", "dashscope_cn"]
                assert "dev_local" not in provider_codes

                # 非开发环境尝试修改 dev_local -> 422 ai_dev_provider_forbidden
                r_dev_forbid = client.put(
                    "/api/v1/platform/ai/providers/dev_local",
                    headers=_auth(p_token),
                    json={
                        "enabled": True,
                        "api_key": "sk-dev-local-12345678",
                        "dev_base_url": "http://127.0.0.1:19999/v1",
                        "expected_version": 0,
                    },
                )
                assert r_dev_forbid.status_code == 422
                assert r_dev_forbid.json()["detail"]["fields"][0]["code"] == "ai_dev_provider_forbidden"

                # 2) 配置 DeepSeek 平台密钥：加密存库、仅回显 last4、审计无明文
                plat_ds_secret = "sk-platform-deepseek-secret-5678"
                r_short_key = client.put(
                    "/api/v1/platform/ai/providers/deepseek",
                    headers=_auth(p_token),
                    json={"enabled": True, "api_key": "short", "expected_version": 0},
                )
                assert r_short_key.status_code == 422

                r_upd_ds = client.put(
                    "/api/v1/platform/ai/providers/deepseek",
                    headers=_auth(p_token),
                    json={"enabled": True, "api_key": plat_ds_secret, "expected_version": 0},
                )
                assert r_upd_ds.status_code == 200, r_upd_ds.text
                ds_body = r_upd_ds.json()
                assert ds_body["enabled"] is True
                assert ds_body["key"] == {"configured": True, "last4": "5678"}
                assert ds_body["version"] == 1
                assert plat_ds_secret not in r_upd_ds.text

                # 乐观锁冲突 -> 409 OBJECT_VERSION_CONFLICT
                r_stale = client.put(
                    "/api/v1/platform/ai/providers/deepseek",
                    headers=_auth(p_token),
                    json={"enabled": True, "expected_version": 0},
                )
                assert r_stale.status_code == 409
                assert r_stale.json()["code"] == ErrorCode.OBJECT_VERSION_CONFLICT.value

                # 配置 dashscope_cn 供应商
                r_upd_qwen = client.put(
                    "/api/v1/platform/ai/providers/dashscope_cn",
                    headers=_auth(p_token),
                    json={"enabled": True, "api_key": "sk-platform-dashscope-9012", "expected_version": 0},
                )
                assert r_upd_qwen.status_code == 200, r_upd_qwen.text

                # 校验数据库中确为密文且平台审计不含明文
                async def _check_platform_db_encryption() -> None:
                    eng = create_platform_engine(db_url)
                    fac = create_platform_session_factory(eng)
                    try:
                        async with fac() as s:
                            row = await s.get(AiProvider, AiProviderCode.DEEPSEEK)
                            assert row is not None
                            assert row.api_key_ciphertext is not None
                            assert plat_ds_secret.encode() not in row.api_key_ciphertext
                            audits = list(
                                (
                                    await s.execute(
                                        select(PlatformAuditLog).where(
                                            PlatformAuditLog.action == AuditAction.PLATFORM_AI_PROVIDER_UPDATED
                                        )
                                    )
                                )
                                .scalars()
                                .all()
                            )
                            assert len(audits) >= 1
                            for a in audits:
                                assert plat_ds_secret not in str(a.detail)
                    finally:
                        await eng.dispose()

                asyncio.run(_check_platform_db_encryption())

                # 3) 新增与修改平台模型
                r_bad_model = client.post(
                    "/api/v1/platform/ai/providers/deepseek/models",
                    headers=_auth(p_token),
                    json={
                        "model_name": "invalid model name!",
                        "display_name": "非法名",
                        "input_price_per_million": "1.0",
                        "output_price_per_million": "2.0",
                        "enabled": True,
                    },
                )
                assert r_bad_model.status_code == 422
                assert r_bad_model.json()["detail"]["fields"][0]["code"] == "ai_model_name_invalid"

                r_m1 = client.post(
                    "/api/v1/platform/ai/providers/deepseek/models",
                    headers=_auth(p_token),
                    json={
                        "model_name": "deepseek-chat",
                        "display_name": "DeepSeek Chat",
                        "input_price_per_million": "2.0000",
                        "output_price_per_million": "8.0000",
                        "enabled": True,
                    },
                )
                assert r_m1.status_code == 201, r_m1.text
                m1_id = r_m1.json()["model_id"]

                r_m2 = client.post(
                    "/api/v1/platform/ai/providers/dashscope_cn/models",
                    headers=_auth(p_token),
                    json={
                        "model_name": "qwen-plus",
                        "display_name": "通义千问 Plus",
                        "input_price_per_million": "0.8000",
                        "output_price_per_million": "2.0000",
                        "enabled": True,
                    },
                )
                assert r_m2.status_code == 201, r_m2.text
                m2_id = r_m2.json()["model_id"]

                r_m3 = client.post(
                    "/api/v1/platform/ai/providers/deepseek/models",
                    headers=_auth(p_token),
                    json={
                        "model_name": "deepseek-reasoner",
                        "display_name": "DeepSeek Reasoner",
                        "input_price_per_million": "4.0000",
                        "output_price_per_million": "16.0000",
                        "enabled": True,
                    },
                )
                assert r_m3.status_code == 201, r_m3.text
                m3_id = r_m3.json()["model_id"]

                r_m_disabled = client.post(
                    "/api/v1/platform/ai/providers/deepseek/models",
                    headers=_auth(p_token),
                    json={
                        "model_name": "deepseek-old",
                        "display_name": "停用模型",
                        "input_price_per_million": "1.0000",
                        "output_price_per_million": "2.0000",
                        "enabled": False,
                    },
                )
                assert r_m_disabled.status_code == 201
                m_disabled_id = r_m_disabled.json()["model_id"]

                # 4) 提示词版本只读清单 + 场景默认路由校验与保存
                r_prompts = client.get("/api/v1/platform/ai/prompt-versions", headers=_auth(p_token))
                assert r_prompts.status_code == 200, r_prompts.text
                versions = r_prompts.json()["items"]
                assert len(versions) == 13
                assert {(item["scene"], item["version"], item["is_default"]) for item in versions} == {
                    *((scene.value, "v1", scene != AiScene.ANALYSIS_CHAT) for scene in AiScene),
                    ("analysis_chat", "v2", False),
                    ("analysis_chat", "v3", False),
                    ("analysis_chat", "v4", False),
                    ("analysis_chat", "v5", False),
                    ("analysis_chat", "v6", False),
                    ("analysis_chat", "v7", False),
                    ("analysis_chat", "v8", True),
                }

                # 主备相同 -> 422 ai_route_same_model
                r_same = client.put(
                    "/api/v1/platform/ai/scene-routes/assistant_chat",
                    headers=_auth(p_token),
                    json={
                        "primary_model_id": m1_id,
                        "backup_model_id": m1_id,
                        "prompt_version": "v1",
                        "expected_version": 0,
                    },
                )
                assert r_same.status_code == 422
                assert r_same.json()["detail"]["fields"][0]["code"] == "ai_route_same_model"

                # 停用模型 -> 422 ai_model_disabled
                r_dis = client.put(
                    "/api/v1/platform/ai/scene-routes/assistant_chat",
                    headers=_auth(p_token),
                    json={
                        "primary_model_id": m_disabled_id,
                        "backup_model_id": None,
                        "prompt_version": "v1",
                        "expected_version": 0,
                    },
                )
                assert r_dis.status_code == 422
                assert r_dis.json()["detail"]["fields"][0]["code"] == "ai_model_disabled"

                # 未知提示词版本 -> 422 ai_prompt_version_unknown
                r_bad_pv = client.put(
                    "/api/v1/platform/ai/scene-routes/assistant_chat",
                    headers=_auth(p_token),
                    json={
                        "primary_model_id": m1_id,
                        "backup_model_id": m2_id,
                        "prompt_version": "v99",
                        "expected_version": 0,
                    },
                )
                assert r_bad_pv.status_code == 422
                assert r_bad_pv.json()["detail"]["fields"][0]["code"] == "ai_prompt_version_unknown"

                # 正常保存 assistant_chat 平台路由
                r_route = client.put(
                    "/api/v1/platform/ai/scene-routes/assistant_chat",
                    headers=_auth(p_token),
                    json={
                        "primary_model_id": m1_id,
                        "backup_model_id": m2_id,
                        "prompt_version": "v1",
                        "expected_version": 0,
                    },
                )
                assert r_route.status_code == 200, r_route.text
                assert r_route.json()["version"] == 1

                r_routes_list = client.get("/api/v1/platform/ai/scene-routes", headers=_auth(p_token))
                assert r_routes_list.status_code == 200
                assert len(r_routes_list.json()["items"]) == 6

                # 停用被平台路由引用的模型 m1 -> 422 ai_model_in_use
                r_in_use_plat = client.patch(
                    f"/api/v1/platform/ai/models/{m1_id}",
                    headers=_auth(p_token),
                    json={"enabled": False, "expected_version": 1},
                )
                assert r_in_use_plat.status_code == 422
                assert r_in_use_plat.json()["detail"]["fields"][0]["code"] == "ai_model_in_use"

                # 5) 平台安全测试连接 + 状态映射 + 零上游响应泄露 + 5 次/分钟限流
                captured_urls: list[str] = []
                responses_queue: list[httpx.Response | Exception] = [
                    httpx.Response(200, json={"id": "ok", "choices": [{"message": {"content": "pong"}}]}),
                    httpx.Response(401, text="SECRET_UPSTREAM_401_BODY"),
                    httpx.Response(429, text="SECRET_UPSTREAM_429_BODY"),
                    httpx.Response(404, text="SECRET_UPSTREAM_404_BODY"),
                    httpx.ReadTimeout("timeout"),
                ]

                def _mock_handler(request: httpx.Request) -> httpx.Response:
                    captured_urls.append(str(request.url))
                    item = responses_queue.pop(0)
                    if isinstance(item, Exception):
                        raise item
                    return item

                set_ai_override(app, get_ai_http_transport, httpx.MockTransport(_mock_handler))
                expected_kinds = [
                    (True, "ok"),
                    (False, "auth_failed"),
                    (False, "rate_limited"),
                    (False, "model_not_found"),
                    (False, "timeout"),
                ]
                for expected_ok, expected_kind in expected_kinds:
                    r_test = client.post(
                        "/api/v1/platform/ai/providers/deepseek/test",
                        headers=_auth(p_token),
                        json={"model_id": m1_id},
                    )
                    assert r_test.status_code == 200, r_test.text
                    body = r_test.json()
                    assert body["ok"] is expected_ok
                    assert body["result_kind"] == expected_kind
                    assert "SECRET_UPSTREAM_" not in r_test.text

                assert all(url == "https://api.deepseek.com/chat/completions" for url in captured_urls)

                # 第 6 次测试连接触发每账号每分钟 5 次限流 -> 429 RATE_LIMITED
                r_test_6th = client.post(
                    "/api/v1/platform/ai/providers/deepseek/test",
                    headers=_auth(p_token),
                    json={"model_id": m1_id},
                )
                assert r_test_6th.status_code == 429
                assert r_test_6th.json()["code"] == ErrorCode.RATE_LIMITED.value

                # 6) 租户 A 管理接口（由租户 A 初始管理员登录）
                ta_token = _login_tenant(
                    client,
                    username=tenant_a.initial_admin_username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )

                # 获取租户 AI 配置：含平台启用模型、2 个核准供应商密钥、全部场景默认（含分析问答）、提示词清单
                r_ts = client.get("/api/v1/tenant/ai/settings", headers=_auth(ta_token))
                assert r_ts.status_code == 200, r_ts.text
                ts_data = r_ts.json()
                assert {k["provider_code"] for k in ts_data["keys"]} == {"deepseek", "dashscope_cn"}
                assert len(ts_data["scene_routes"]) == 6
                chat_route = next(x for x in ts_data["scene_routes"] if x["scene"] == "assistant_chat")
                assert chat_route["source"] == "platform"
                assert chat_route["primary_model_id"] == m1_id

                # 租户绑定 dev_local 密钥 -> 422 ai_provider_not_approved
                r_tk_dev = client.put(
                    "/api/v1/tenant/ai/keys/dev_local",
                    headers=_auth(ta_token),
                    json={"api_key": "sk-tenant-forbid-1234", "expected_version": 0},
                )
                assert r_tk_dev.status_code == 422
                assert r_tk_dev.json()["detail"]["fields"][0]["code"] == "ai_provider_not_approved"

                # 租户配置 deepseek 自有密钥
                tenant_ds_secret = "sk-tenant-a-deepseek-4321"
                r_tk = client.put(
                    "/api/v1/tenant/ai/keys/deepseek",
                    headers=_auth(ta_token),
                    json={"api_key": tenant_ds_secret, "expected_version": 0},
                )
                assert r_tk.status_code == 200, r_tk.text
                assert r_tk.json()["configured"] is True
                assert r_tk.json()["last4"] == "4321"
                assert tenant_ds_secret not in r_tk.text

                # 确认租户库密文与租户审计零明文
                async def _check_tenant_key_db() -> None:
                    eng = create_platform_engine(db_url)
                    fac = create_platform_session_factory(eng)
                    pool = TenantEnginePool()
                    try:
                        async with (
                            fac() as ps,
                            open_tenant_session(tenant_a.tenant_id, platform_session=ps, engine_pool=pool) as ts,
                        ):
                            krow = await ts.get(AiTenantKey, AiProviderCode.DEEPSEEK)
                            assert krow is not None
                            assert tenant_ds_secret.encode() not in krow.api_key_ciphertext
                            audits = list((await ts.execute(select(TenantAuditEvent))).scalars().all())
                            for a in audits:
                                assert tenant_ds_secret not in str(a.detail)
                    finally:
                        await pool.dispose_all()
                        await eng.dispose()

                asyncio.run(_check_tenant_key_db())

                # 两级路由均不可选用只支持部分分析意图的历史版本，拒绝后版本号不变。
                for scope, token, extra in (
                    ("platform", p_token, {}),
                    ("tenant", ta_token, {"key_source": "platform"}),
                ):
                    for version in ("v1", "v2", "v3", "v4", "v5", "v6", "v7", "v8"):
                        response = client.put(
                            f"/api/v1/{scope}/ai/scene-routes/analysis_chat",
                            headers=_auth(token),
                            json={
                                **extra,
                                "primary_model_id": m1_id,
                                "backup_model_id": None,
                                "prompt_version": version,
                                "expected_version": 0,
                            },
                        )
                        if version == "v8":
                            assert response.status_code == 200, response.text
                            assert response.json()["prompt_version"] == version
                        else:
                            assert response.status_code == 422, response.text
                            field = response.json()["detail"]["fields"][0]
                            assert field["code"] == "ai_prompt_version_incompatible"
                            assert "不支持自然语言条件提案" in field["message"]

                # 租户使用未配置自有密钥的供应商保存 key_source=tenant 路由 -> 422 ai_tenant_key_missing
                r_missing_tk = client.put(
                    "/api/v1/tenant/ai/scene-routes/list_filter",
                    headers=_auth(ta_token),
                    json={
                        "key_source": "tenant",
                        "primary_model_id": m2_id,
                        "backup_model_id": None,
                        "prompt_version": "v1",
                        "expected_version": 0,
                    },
                )
                assert r_missing_tk.status_code == 422
                assert r_missing_tk.json()["detail"]["fields"][0]["code"] == "ai_tenant_key_missing"

                # 租户覆盖 list_filter 路由引用平台未引用的 m3（deepseek-reasoner）+ key_source=tenant
                r_tr = client.put(
                    "/api/v1/tenant/ai/scene-routes/list_filter",
                    headers=_auth(ta_token),
                    json={
                        "key_source": "tenant",
                        "primary_model_id": m3_id,
                        "backup_model_id": None,
                        "prompt_version": "v1",
                        "expected_version": 0,
                    },
                )
                assert r_tr.status_code == 200, r_tr.text
                assert r_tr.json()["source"] == "tenant"
                assert r_tr.json()["key_source"] == "tenant"

                # 平台管理员尝试停用仅被租户路由引用的 m3 -> 422 ai_model_in_use
                r_in_use_tenant = client.patch(
                    f"/api/v1/platform/ai/models/{m3_id}",
                    headers=_auth(p_token),
                    json={"enabled": False, "expected_version": 1},
                )
                assert r_in_use_tenant.status_code == 422
                assert r_in_use_tenant.json()["detail"]["fields"][0]["code"] == "ai_model_in_use"

                # 租户尝试删除被 tenant 路由引用的 deepseek 自有密钥 -> 422 ai_tenant_key_in_use
                r_del_in_use = client.delete("/api/v1/tenant/ai/keys/deepseek", headers=_auth(ta_token))
                assert r_del_in_use.status_code == 422
                assert r_del_in_use.json()["detail"]["fields"][0]["code"] == "ai_tenant_key_in_use"

                # 租户安全测试连接（成功）
                responses_queue.append(httpx.Response(200, json={"id": "ok-tenant"}))
                r_tk_test = client.post(
                    "/api/v1/tenant/ai/keys/deepseek/test",
                    headers=_auth(ta_token),
                    json={"model_id": m3_id},
                )
                assert r_tk_test.status_code == 200, r_tk_test.text
                assert r_tk_test.json()["ok"] is True
                assert r_tk_test.json()["result_kind"] == "ok"

                # 重置租户路由覆盖后，可顺利删除自有密钥
                r_reset = client.delete("/api/v1/tenant/ai/scene-routes/list_filter", headers=_auth(ta_token))
                assert r_reset.status_code == 204
                r_del_ok = client.delete("/api/v1/tenant/ai/keys/deepseek", headers=_auth(ta_token))
                assert r_del_ok.status_code == 204

                # 7) 平台与租户按月用量统计 & 跨租户隔离断言
                now_utc = datetime.now(UTC)
                month_start = shanghai_month_start(now_utc)
                today_cn = shanghai_now_date(now_utc)
                month_str = month_start.strftime("%Y-%m")

                async def _seed_usage() -> None:
                    eng = create_platform_engine(db_url)
                    fac = create_platform_session_factory(eng)
                    try:
                        async with fac() as s, s.begin():
                            s.add(
                                AiQuotaMonth(
                                    tenant_id=tenant_a.tenant_id,
                                    month=month_start,
                                    used_tokens=1500,
                                    reserved_tokens=200,
                                    used_cost_cny=Decimal("0.015000"),
                                )
                            )
                            s.add(
                                AiQuotaMonth(
                                    tenant_id=tenant_b.tenant_id,
                                    month=month_start,
                                    used_tokens=9900,
                                    reserved_tokens=0,
                                    used_cost_cny=Decimal("0.099000"),
                                )
                            )
                            s.add_all(
                                [
                                    AiUsageDaily(
                                        usage_date=today_cn,
                                        tenant_id=tenant_a.tenant_id,
                                        provider_code=AiProviderCode.DEEPSEEK,
                                        model_name="deepseek-chat",
                                        scene=AiScene.ASSISTANT_CHAT,
                                        key_source=AiKeySource.PLATFORM,
                                        call_count=2,
                                        fallback_count=1,
                                        error_count=0,
                                        input_tokens=1000,
                                        output_tokens=500,
                                        cost_cny=Decimal("0.015000"),
                                    ),
                                    AiUsageDaily(
                                        usage_date=today_cn,
                                        tenant_id=tenant_a.tenant_id,
                                        provider_code=AiProviderCode.DEEPSEEK,
                                        model_name="deepseek-reasoner",
                                        scene=AiScene.LIST_FILTER,
                                        key_source=AiKeySource.TENANT,
                                        call_count=3,
                                        fallback_count=0,
                                        error_count=1,
                                        input_tokens=400,
                                        output_tokens=100,
                                        cost_cny=Decimal("0.005000"),
                                    ),
                                    AiUsageDaily(
                                        usage_date=today_cn,
                                        tenant_id=tenant_b.tenant_id,
                                        provider_code=AiProviderCode.DASHSCOPE_CN,
                                        model_name="qwen-plus",
                                        scene=AiScene.RECORD_SUMMARY,
                                        key_source=AiKeySource.PLATFORM,
                                        call_count=5,
                                        fallback_count=0,
                                        error_count=0,
                                        input_tokens=6000,
                                        output_tokens=3900,
                                        cost_cny=Decimal("0.099000"),
                                    ),
                                ]
                            )
                    finally:
                        await eng.dispose()

                asyncio.run(_seed_usage())

                r_pu = client.get(f"/api/v1/platform/ai/usage?month={month_str}", headers=_auth(p_token))
                assert r_pu.status_code == 200, r_pu.text
                pu = r_pu.json()
                assert pu["total_used_tokens"] == 11400
                assert pu["total_reserved_tokens"] == 200
                assert pu["total_calls"] == 10
                assert pu["total_fallbacks"] == 1
                assert len(pu["tenants"]) == 2

                r_tu_a = client.get(f"/api/v1/tenant/ai/usage?month={month_str}", headers=_auth(ta_token))
                assert r_tu_a.status_code == 200, r_tu_a.text
                tu_a = r_tu_a.json()
                assert tu_a["used_tokens"] == 1500
                assert tu_a["reserved_tokens"] == 200
                assert tu_a["platform_key"]["total_tokens"] == 1500
                assert tu_a["tenant_key"]["total_tokens"] == 500
                # 租户 A 绝不含租户 B 的模型/用量
                assert all(item["model_name"] != "qwen-plus" for item in tu_a["by_model"])

            # 8) 开发环境单独校验：dev_local 可见并可配置回环地址，拒绝对外 http://
            app_dev = create_app(settings=_build_settings(db_url, storage_root, app_env=AppEnv.DEVELOPMENT))
            with TestClient(app_dev) as dev_client:
                p_dev_token = _login_platform(dev_client, username=platform_user, password=platform_pwd)
                r_dev_list = dev_client.get("/api/v1/platform/ai/providers", headers=_auth(p_dev_token))
                assert r_dev_list.status_code == 200
                assert "dev_local" in [item["provider_code"] for item in r_dev_list.json()["items"]]

                r_bad_url = dev_client.put(
                    "/api/v1/platform/ai/providers/dev_local",
                    headers=_auth(p_dev_token),
                    json={
                        "enabled": True,
                        "api_key": "sk-dev-local-12345678",
                        "dev_base_url": "http://public-host.example.com/v1",
                        "expected_version": 0,
                    },
                )
                assert r_bad_url.status_code == 422

                r_ok_dev = dev_client.put(
                    "/api/v1/platform/ai/providers/dev_local",
                    headers=_auth(p_dev_token),
                    json={
                        "enabled": True,
                        "api_key": "sk-dev-local-12345678",
                        "dev_base_url": "http://127.0.0.1:19999/v1",
                        "expected_version": 0,
                    },
                )
                assert r_ok_dev.status_code == 200, r_ok_dev.text
                assert r_ok_dev.json()["dev_base_url"] == "http://127.0.0.1:19999/v1"
        finally:
            asyncio.run(cleanup_golden_sample(sample))
