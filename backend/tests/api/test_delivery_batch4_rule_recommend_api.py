"""第 4 批交付整改（#413 / BL-017）AI 业务规则映射推荐安全边界、主备切备与实测反例（真实 PG18 + 模拟模型）。"""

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
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart, UserPromptPart
from pydantic_ai.models import Model
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.usage import RequestUsage

from app.ai.gateway import ResolvedModelTarget
from app.ai.providers import build_provider_key_aad
from app.core.ai_deps import get_ai_inner_model_builder
from app.core.config_registry import ANALYSIS_MODEL_ACCESS_LEVELS_KEY
from app.core.secret_box import SecretBox, generate_encryption_key
from app.core.settings import AppEnv, Settings
from app.db.ai_enums import AiProviderCode, AiScene
from app.db.platform.accounts import PlatformAdmin
from app.db.platform.ai import AiModel, AiPlatformSceneRoute, AiProvider
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.tenant.analysis import AnalysisModelAccessRecord, AnalysisRuleVersion
from app.main import create_app
from app.tenancy import dispose_all_tenant_engines, open_tenant_session
from tests.ai_overrides import set_ai_override
from tests.api.test_analysis_chat import set_tenant_model_tier_grants
from tests.api.test_q2_01_autonomous_model_decision_api import _headers, _login_tenant
from tests.conftest import TEST_STORAGE_ROOT, temporary_platform_database
from tests.fixtures.permission_matrix_sample import build_golden_sample, cleanup_golden_sample


def _csv_b64(rows: list[str]) -> str:
    return base64.b64encode("\n".join(rows).encode("utf-8")).decode("ascii")


async def _seed_v6_primary_and_backup_routes(platform_url: str, *, enc_key: str) -> tuple[UUID, UUID]:
    engine = create_platform_engine(platform_url)
    factory = create_platform_session_factory(engine)
    box = SecretBox(enc_key)
    try:
        async with factory() as s, s.begin():
            adm = (await s.scalars(sa.select(PlatformAdmin).limit(1))).first()
            assert adm is not None
            adm_id = adm.account_id
            s.add_all(
                [
                    AiProvider(
                        provider_code=AiProviderCode.DEEPSEEK,
                        enabled=True,
                        api_key_ciphertext=box.encrypt(
                            "sk-test-batch4-primary-1234",
                            aad=build_provider_key_aad(AiProviderCode.DEEPSEEK, tenant_id=None),
                        ),
                        key_last4="1234",
                        version=1,
                        updated_by_account_id=adm_id,
                    ),
                    AiProvider(
                        provider_code=AiProviderCode.DASHSCOPE_CN,
                        enabled=True,
                        api_key_ciphertext=box.encrypt(
                            "sk-test-batch4-backup-5678",
                            aad=build_provider_key_aad(AiProviderCode.DASHSCOPE_CN, tenant_id=None),
                        ),
                        key_last4="5678",
                        version=1,
                        updated_by_account_id=adm_id,
                    ),
                ]
            )
            primary = AiModel(
                provider_code=AiProviderCode.DEEPSEEK,
                model_name="deepseek-chat",
                display_name="DeepSeek 主模型",
                input_price_per_million=Decimal("10.0"),
                output_price_per_million=Decimal("20.0"),
                enabled=True,
                version=1,
                updated_by_account_id=adm_id,
            )
            backup = AiModel(
                provider_code=AiProviderCode.DASHSCOPE_CN,
                model_name="qwen-plus",
                display_name="通义备选模型",
                input_price_per_million=Decimal("10.0"),
                output_price_per_million=Decimal("20.0"),
                enabled=True,
                version=1,
                updated_by_account_id=adm_id,
            )
            s.add_all([primary, backup])
            await s.flush()
            await s.execute(sa.text("UPDATE plans SET ai_requests_per_user_per_minute = 300"))
            for scene in AiScene:
                s.add(
                    AiPlatformSceneRoute(
                        scene=scene,
                        primary_model_id=primary.id,
                        backup_model_id=backup.id,
                        prompt_version="v6" if scene is AiScene.ANALYSIS_CHAT else "v1",
                        version=1,
                        updated_by_account_id=adm_id,
                    )
                )
            return primary.id, backup.id
    finally:
        await engine.dispose()


def _set_tenant_model_access_levels(client: TestClient, hdr: dict[str, str], raw_levels: str) -> None:
    get_r = client.get("/api/v1/tenant/settings", headers=hdr)
    assert get_r.status_code == 200, get_r.text
    version = int(get_r.json()["config_version"])
    r = client.put(
        "/api/v1/tenant/settings",
        headers=hdr,
        json={
            "expected_version": version,
            "changes": [{"key": ANALYSIS_MODEL_ACCESS_LEVELS_KEY, "action": "set", "value": raw_levels}],
        },
    )
    assert r.status_code == 200, r.text


def test_bl017_rule_recommend_egress_isolation_failover_narrowing_and_zero_auto_save(
    platform_admin_url: str,
) -> None:
    """全链路验证 BL-017 外发零泄露（含旧规则自定义文案）、read∩run 交集、主备重验、等待期撤权与零自动生效。"""
    enc_key = generate_encryption_key()
    with temporary_platform_database(platform_admin_url) as (_db_name, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        primary_id, backup_id = asyncio.run(_seed_v6_primary_and_backup_routes(p_url, enc_key=enc_key))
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
                token = _login_tenant(
                    client,
                    username=tenant_a.initial_admin_username,
                    tenant_id=tenant_a.tenant_id,
                )
                hdr = _headers(token)
                me_emp = client.get("/api/v1/session/me", headers=hdr).json()["employee"]
                me_emp_id = str(me_emp["employee_id"])
                proj_r = client.post(
                    "/api/v1/tenant/analysis/projects",
                    headers=hdr,
                    json={"name": "BL017规则推荐项目"},
                )
                assert proj_r.status_code == 200, proj_r.text
                proj_id = str(proj_r.json()["id"])

                # 1. 创建含同义品牌、PII 文本、涉敏列及不同区域的测试文件数据集
                ds_r = client.post(
                    "/api/v1/tenant/analysis/datasets/file",
                    headers=hdr,
                    json={
                        "name": "绝密商业品牌台账表",
                        "original_filename": "brands.csv",
                        "batch_label": "首期",
                        "xlsx": _csv_b64(
                            [
                                "region,brand,secret_note,phone,price",
                                "华东,华为,备注1,13812345678,100",
                                "华东,HUAWEI,备注2,13900001111,120",
                                "华东,华为技术,备注3,13700002222,130",
                                "华东,13812345678,备注4,13600003333,140",
                                "华东,alice@secret.cn,备注5,13500004444,150",
                                "华南,南区独有品牌OMEGA,备注6,13400005555,160",
                            ]
                        ),
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": [
                            {"index": 1, "name": "region", "kind": "dimension"},
                            {"index": 2, "name": "brand", "kind": "dimension"},
                            {"index": 3, "name": "secret_note", "kind": "dimension"},
                            {"index": 4, "name": "phone", "kind": "dimension"},
                            {"index": 5, "name": "price", "kind": "measure"},
                        ],
                    },
                )
                assert ds_r.status_code == 200, ds_r.text
                ds_id = str(ds_r.json()["id"])

                # 2. 创建一个已有规则集，包含手填的自定义敏感目标文案，证明绝不会外发给模型
                rs_r = client.post(
                    "/api/v1/tenant/analysis/rules",
                    headers=hdr,
                    json={
                        "name": "品牌归并规则集",
                        "rule_kind": "value_mapping",
                        "rules": [
                            {
                                "kind": "value_mapping",
                                "source": "旧值A",
                                "target": "机密手填规则目标XYZ999",
                            }
                        ],
                    },
                )
                assert rs_r.status_code == 200, rs_r.text
                rule_set_id = str(rs_r.json()["id"])

                # 3. 策略：run 放行全表，read 仅限 region=华东、secret_note 隐藏、phone 脱敏，model=sample
                pol_r = client.put(
                    f"/api/v1/tenant/analysis/datasets/{ds_id}/policies",
                    headers=hdr,
                    json={
                        "version": 1,
                        "policies": [
                            {
                                "effect": "allow",
                                "grantee_type": "employee",
                                "grantee_id": me_emp_id,
                                "row_scope_mode": "business_key",
                                "row_scope_config": {"filters": [{"column": "region", "values": ["华东"]}]},
                                "field_policies": {"secret_note": "hide", "phone": "mask"},
                                "allowed_operations": ["read"],
                                "model_access_level": "sample",
                            },
                            {
                                "project_id": proj_id,
                                "effect": "allow",
                                "grantee_type": "employee",
                                "grantee_id": me_emp_id,
                                "row_scope_mode": "all_rows",
                                "field_policies": {},
                                "allowed_operations": ["run"],
                                "model_access_level": "sample",
                            },
                        ],
                    },
                )
                assert pol_r.status_code == 200, pol_r.text

                # 租户开放非连续档位 schema,sample（刻意关闭 summary），验证外发 samples 中 count 必须全为 None
                _set_tenant_model_access_levels(client, hdr, "schema,sample")
                set_tenant_model_tier_grants(client, hdr, {primary_id: "sample", backup_id: "schema"})

                captured_payloads: list[dict[str, Any]] = []
                model_calls: list[str] = []
                mode_state: dict[str, Any] = {"mode": "happy"}

                def _builder(
                    target: ResolvedModelTarget,
                    _timeout: float,
                ) -> tuple[Model, None]:
                    async def _respond(messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
                        model_calls.append(target.model_name)
                        user_part = messages[0].parts[1]
                        assert isinstance(user_part, UserPromptPart)
                        raw_body = str(user_part.content)
                        parsed = json.loads(raw_body)[0]
                        captured_payloads.append(parsed)

                        if mode_state["mode"] == "primary_503" and target.model_id == primary_id:
                            raise ModelHTTPError(status_code=503, model_name=target.model_name, body="upstream busy")

                        if mode_state["mode"] == "narrow_during_wait":
                            # 模拟等待模型响应期间权限收紧（read 行域缩小为不存在的区域）
                            async with (
                                app.state.platform_session_factory() as ps,
                                open_tenant_session(
                                    tenant_a.tenant_id,
                                    platform_session=ps,
                                    engine_pool=app.state.tenant_engine_pool,
                                ) as ts,
                            ):
                                await ts.execute(
                                    sa.text(
                                        "UPDATE analysis_dataset_policies "
                                        "SET row_scope_config = CAST(:cfg AS jsonb) "
                                        "WHERE dataset_id = :ds AND row_scope_mode = 'business_key'"
                                    ),
                                    {
                                        "cfg": json.dumps({"filters": [{"column": "region", "values": ["华北"]}]}),
                                        "ds": UUID(ds_id),
                                    },
                                )
                                await ts.commit()

                        samples_in = parsed["samples"]
                        codes = [s["code"] for s in samples_in if s["text"] in {"HUAWEI", "华为技术"}]
                        return ModelResponse(
                            parts=[
                                ToolCallPart(
                                    tool_name="final_result",
                                    args={
                                        "candidates": [
                                            {
                                                "source_codes": codes or [samples_in[0]["code"]],
                                                "target": "华为",
                                                "case_sensitive": False,
                                                "confidence": "high",
                                                "rationale": "统一英文与全称变体为标准品牌简称",
                                            }
                                        ]
                                    },
                                    tool_call_id="tc_rule_rec",
                                )
                            ],
                            usage=RequestUsage(input_tokens=120, output_tokens=60),
                        )

                    return FunctionModel(_respond), None

                set_ai_override(app, get_ai_inner_model_builder, _builder)

                # 4. 正常推荐：校验代号外发、PII 过滤、read∩run 交集、旧规则文案零外发、无 summary 不发频次、零落盘
                rec_r = client.post(
                    "/api/v1/tenant/analysis/rules/recommend-mappings",
                    headers=hdr,
                    json={
                        "dataset_id": ds_id,
                        "column": "brand",
                        "project_id": proj_id,
                        "rule_set_id": rule_set_id,
                        "mapping_style": "merge_synonyms",
                        "max_distinct_values": 20,
                    },
                )
                assert rec_r.status_code == 200, rec_r.text
                rb = rec_r.json()
                assert rb["requires_human_review"] is True
                assert rb["effective_model_access_level"] == "sample"
                assert rb["used_model_name"] == "deepseek-chat"
                assert rb["used_attempt"] == "primary"
                assert len(rb["candidates"]) == 1
                assert set(rb["candidates"][0]["sources"]) == {"HUAWEI", "华为技术"}
                assert rb["candidates"][0]["target"] == "华为"

                # 严格断言实际发往模拟网关的报文内容
                assert len(captured_payloads) == 1
                sent_json = json.dumps(captured_payloads[0], ensure_ascii=False)
                assert captured_payloads[0]["dataset_code"] == "D1"
                assert captured_payloads[0]["field_code"] == "F1"
                assert "existing_targets" not in captured_payloads[0]
                assert "绝密商业品牌台账表" not in sent_json
                assert '"brand"' not in sent_json
                assert "13812345678" not in sent_json
                assert "alice@secret.cn" not in sent_json
                assert "南区独有品牌OMEGA" not in sent_json  # read∩run 交集确保华南行未采样
                assert "机密手填规则目标XYZ999" not in sent_json  # 旧规则自定义文案零外发
                assert all(s["count"] is None for s in captured_payloads[0]["samples"])  # 无 summary 不发频次

                # 断言零自动落盘：规则集版本仍为 1
                rs_after = client.get(f"/api/v1/tenant/analysis/rules/{rule_set_id}", headers=hdr)
                assert rs_after.status_code == 200
                assert rs_after.json()["latest_version"] == 1
                assert len(rs_after.json()["versions"]) == 1

                # 断言访问记录可按 access_scope=rule_recommend 查询
                rec_logs = client.get(
                    "/api/v1/tenant/analysis/model-access-records",
                    headers=hdr,
                    params={"access_scope": "rule_recommend"},
                )
                assert rec_logs.status_code == 200, rec_logs.text
                assert rec_logs.json()["total"] >= 1
                assert rec_logs.json()["items"][0]["dispatched_to_provider"] is True
                assert rec_logs.json()["items"][0]["outcome"] == "ok"

                # 5. 主模型 503 切备，但备选仅获 schema 授权 -> 备选必须被 Q16 阻断且零发送
                model_calls.clear()
                mode_state["mode"] = "primary_503"
                fb_denied = client.post(
                    "/api/v1/tenant/analysis/rules/recommend-mappings",
                    headers=hdr,
                    json={"dataset_id": ds_id, "column": "brand", "project_id": proj_id},
                )
                assert fb_denied.status_code == 403, fb_denied.text
                assert model_calls == ["deepseek-chat"]  # qwen-plus 零调用

                # 授权备选模型为 sample 后切备成功
                set_tenant_model_tier_grants(client, hdr, {primary_id: "sample", backup_id: "sample"})
                model_calls.clear()
                fb_ok = client.post(
                    "/api/v1/tenant/analysis/rules/recommend-mappings",
                    headers=hdr,
                    json={"dataset_id": ds_id, "column": "brand", "project_id": proj_id},
                )
                assert fb_ok.status_code == 200, fb_ok.text
                assert fb_ok.json()["used_attempt"] == "fallback"
                assert fb_ok.json()["used_model_name"] == "qwen-plus"
                assert model_calls == ["deepseek-chat", "qwen-plus"]

                # 6. 等待模型响应期间行域缩小/变更 -> 还原真实值给前端前复核拦截，零旧值返回
                mode_state["mode"] = "narrow_during_wait"
                narrow_r = client.post(
                    "/api/v1/tenant/analysis/rules/recommend-mappings",
                    headers=hdr,
                    json={"dataset_id": ds_id, "column": "brand", "project_id": proj_id},
                )
                assert narrow_r.status_code == 403, narrow_r.text
                assert "HUAWEI" not in narrow_r.text
                assert "华为技术" not in narrow_r.text

                # 恢复华东行域，验证安全负例：隐藏列 422、脱敏/敏感列 403、数值列 422、涉人集 403 且写阻断审计
                mode_state["mode"] = "happy"
                pol_restore = client.put(
                    f"/api/v1/tenant/analysis/datasets/{ds_id}/policies",
                    headers=hdr,
                    json={
                        "version": 2,
                        "policies": [
                            {
                                "effect": "allow",
                                "grantee_type": "employee",
                                "grantee_id": me_emp_id,
                                "row_scope_mode": "business_key",
                                "row_scope_config": {"filters": [{"column": "region", "values": ["华东"]}]},
                                "field_policies": {"secret_note": "hide", "phone": "mask"},
                                "allowed_operations": ["read", "run"],
                                "model_access_level": "sample",
                            }
                        ],
                    },
                )
                assert pol_restore.status_code == 200, pol_restore.text

                model_calls.clear()
                assert (
                    client.post(
                        "/api/v1/tenant/analysis/rules/recommend-mappings",
                        headers=hdr,
                        json={"dataset_id": ds_id, "column": "secret_note"},
                    ).status_code
                    == 422
                )
                assert (
                    client.post(
                        "/api/v1/tenant/analysis/rules/recommend-mappings",
                        headers=hdr,
                        json={"dataset_id": ds_id, "column": "phone"},
                    ).status_code
                    == 403
                )
                assert (
                    client.post(
                        "/api/v1/tenant/analysis/rules/recommend-mappings",
                        headers=hdr,
                        json={"dataset_id": ds_id, "column": "price"},
                    ).status_code
                    == 422
                )

                emp_ds_r = client.post(
                    "/api/v1/tenant/analysis/datasets",
                    headers=hdr,
                    json={
                        "name": "BL017涉人员工集",
                        "definition": {"kind": "employees"},
                    },
                )
                assert emp_ds_r.status_code == 200
                emp_ds_id = str(emp_ds_r.json()["id"])
                assert (
                    client.post(
                        "/api/v1/tenant/analysis/rules/recommend-mappings",
                        headers=hdr,
                        json={"dataset_id": emp_ds_id, "column": "部门"},
                    ).status_code
                    == 403
                )
                assert model_calls == []  # 全部被前置拦截，零供应商外发

                # 验证数据库里同时存在 blocked(preflight, dispatched=False) 与 fallback 拦截记录
                async def _count_blocked_records() -> tuple[int, int]:
                    async with (
                        app.state.platform_session_factory() as ps,
                        open_tenant_session(
                            tenant_a.tenant_id,
                            platform_session=ps,
                            engine_pool=app.state.tenant_engine_pool,
                        ) as ts,
                    ):
                        preflight_blocked = int(
                            await ts.scalar(
                                sa.select(sa.func.count(AnalysisModelAccessRecord.id)).where(
                                    AnalysisModelAccessRecord.access_scope == "rule_recommend",
                                    AnalysisModelAccessRecord.attempt == "preflight",
                                    AnalysisModelAccessRecord.dispatched_to_provider.is_(False),
                                )
                            )
                            or 0
                        )
                        rv_count = int(
                            await ts.scalar(
                                sa.select(sa.func.count(AnalysisRuleVersion.id)).where(
                                    AnalysisRuleVersion.rule_set_id == UUID(rule_set_id)
                                )
                            )
                            or 0
                        )
                        return preflight_blocked, rv_count

                pf_blocked, rv_count = asyncio.run(_count_blocked_records())
                assert pf_blocked >= 2
                assert rv_count == 1  # 全程零自动保存规则
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))
