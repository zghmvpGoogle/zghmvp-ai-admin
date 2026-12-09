"""V2-Pack 5 考核方案上传绑定、AI 提取、月度对比、逐条确认、标准答案试算、双人高危审批发布与对象级授权集成测试。"""

from __future__ import annotations

import asyncio
import io
import json
import secrets
import zipfile
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, ToolCallPart, UserPromptPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy import select, update

from app.ai.providers import build_provider_key_aad
from app.auth.guard import get_clock
from app.auth.permissions import (
    APPROVAL_REQUEST_READ,
    ASSESSMENT_FORMULA_EDIT,
    ASSESSMENT_FORMULA_PUBLISH_REQUEST,
    ASSESSMENT_SCHEME_MANAGE,
    ASSESSMENT_SCHEME_READ,
    FILE_ITEM_UPLOAD,
    ORG_DEPARTMENT_READ,
)
from app.auth.policy_version import PolicyChangePublisher
from app.auth.service_keys import is_service_account_forbidden_permission
from app.auth.tenant_audit import TenantAuditAction
from app.core.errors import ErrorCode
from app.core.secret_box import SecretBox, generate_encryption_key
from app.core.settings import AppEnv, Settings
from app.db.ai_enums import AiProviderCode, AiScene
from app.db.platform.accounts import PlatformAccount, PlatformAdmin
from app.db.platform.ai import AiModel, AiPlatformSceneRoute, AiProvider
from app.db.platform.approvals import ApprovalAction, ApprovalStatus
from app.db.platform.audit import AuditAction, PlatformAuditLog
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.tenant.assessments import AssessmentFormulaVersion
from app.db.tenant.audit import TenantAuditEvent
from app.db.tenant.employees import Employee
from app.db.tenant.files import FileStatus, StoredFile
from app.main import create_app
from app.modules.assessments import service as assessments_service
from app.modules.assessments.schemas import AssessmentExtractFormulaPayload
from app.modules.roles import service as roles_service
from app.tasks.app import import_task_modules
from app.tasks.outbox_relay import relay_tenant_outbox
from app.tasks.worker import drain_queued_tasks_once
from app.tenancy import TenantEnginePool, open_tenant_session
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import (
    GOLDEN_ACCOUNT_PASSWORD,
    build_golden_sample,
    cleanup_golden_sample,
)


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _login_tenant(client: TestClient, *, username: str, tenant_id: UUID) -> str:
    client.cookies.clear()
    r1 = client.post("/api/v1/session/login", json={"login": username, "password": GOLDEN_ACCOUNT_PASSWORD})
    assert r1.status_code == 200, r1.text
    r2 = client.post(
        "/api/v1/session/tenant",
        headers=_auth(r1.json()["access_token"]),
        json={"tenant_id": str(tenant_id)},
    )
    assert r2.status_code == 200, r2.text
    client.cookies.clear()
    return str(r2.json()["access_token"])


def _login_platform(client: TestClient, *, username: str) -> str:
    client.cookies.clear()
    r1 = client.post("/api/v1/session/login", json={"login": username, "password": GOLDEN_ACCOUNT_PASSWORD})
    assert r1.status_code == 200, r1.text
    r2 = client.post("/api/v1/session/platform", headers=_auth(r1.json()["access_token"]))
    assert r2.status_code == 200, r2.text
    client.cookies.clear()
    return str(r2.json()["access_token"])


def _make_settings(p_url: str, signing_key: str, enc_key: str, storage_root: Path) -> Settings:
    return Settings(
        platform_database_url=SecretStr(p_url),
        token_signing_key=SecretStr(signing_key),
        config_encryption_key=SecretStr(enc_key),
        app_env=AppEnv.TEST,
        file_storage_root=storage_root,
    )


def _make_docx_bytes(paragraphs: list[str]) -> bytes:
    w_ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    body = "".join(f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paragraphs)
    doc_xml = (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:document xmlns:w="{w_ns}"><w:body>{body}</w:body></w:document>'
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", '<?xml version="1.0"?><Types/>')
        zf.writestr("word/document.xml", doc_xml.encode("utf-8"))
    return buf.getvalue()


def _upload_staged_file_via_multipart(
    client: TestClient,
    *,
    token: str,
    filename: str,
    content: bytes,
    declared_mime_type: str,
) -> UUID:
    init_resp = client.post(
        "/api/v1/tenant/files/multipart",
        headers=_auth(token),
        json={
            "category": "staged_upload",
            "original_name": filename,
            "total_size_bytes": len(content),
            "part_size_bytes": 65536,
            "declared_mime_type": declared_mime_type,
        },
    )
    assert init_resp.status_code == 201, init_resp.text
    sid = init_resp.json()["session_id"]
    put_resp = client.put(
        f"/api/v1/tenant/files/multipart/{sid}/parts/1",
        headers={**_auth(token), "Content-Type": "application/octet-stream"},
        content=content,
    )
    assert put_resp.status_code == 200, put_resp.text
    comp_resp = client.post(
        f"/api/v1/tenant/files/multipart/{sid}/complete",
        headers=_auth(token),
        json={},
    )
    assert comp_resp.status_code == 200, comp_resp.text
    return UUID(comp_resp.json()["file_id"])


async def _lookup_admin_ids(
    platform_url: str,
    *,
    tenant_id: UUID,
    tenant_admin_account_id: UUID,
) -> tuple[UUID, UUID, str]:
    """查询租户初始管理员 employee_id 以及平台管理员 (account_id, username)。"""
    p_engine = create_platform_engine(platform_url)
    p_factory = create_platform_session_factory(p_engine)
    pool = TenantEnginePool()
    try:
        async with p_factory() as p_sess:
            plat_row = (
                await p_sess.execute(
                    select(PlatformAccount.id, PlatformAccount.username)
                    .join(PlatformAdmin, PlatformAdmin.account_id == PlatformAccount.id)
                    .limit(1)
                )
            ).one()
            async with open_tenant_session(tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess:
                admin1_emp_id = (
                    await t_sess.execute(select(Employee.id).where(Employee.account_id == tenant_admin_account_id))
                ).scalar_one()
        return admin1_emp_id, plat_row[0], str(plat_row[1])
    finally:
        await pool.dispose_all()
        await p_engine.dispose()


async def _promote_employee_to_tenant_admin(
    platform_url: str,
    *,
    tenant_id: UUID,
    employee_id: UUID,
    actor_account_id: UUID,
    actor_employee_id: UUID,
    now: datetime,
) -> None:
    p_engine = create_platform_engine(platform_url)
    p_factory = create_platform_session_factory(p_engine)
    pool = TenantEnginePool()
    try:
        async with (
            p_factory() as p_sess,
            open_tenant_session(tenant_id, platform_session=p_sess, engine_pool=pool, now=now) as t_sess,
        ):
            await roles_service.grant_tenant_admin_execute(
                t_sess,
                tenant_id=tenant_id,
                employee_id=employee_id,
                approval_id=uuid4(),
                actor_account_id=actor_account_id,
                actor_employee_id=actor_employee_id,
                cross_tier=False,
                publisher=PolicyChangePublisher(platform_engine=p_engine, cache=None),
                now=now,
            )
            await t_sess.commit()
    finally:
        await pool.dispose_all()
        await p_engine.dispose()


async def _seed_assessment_extract_ai_route(
    platform_url: str,
    *,
    enc_key: str,
) -> None:
    """在平台库登记 dev_local / deepseek 模型与 assessment_extract 默认路由，用于验证真实 GatewayModel 外发。"""
    p_engine = create_platform_engine(platform_url)
    p_factory = create_platform_session_factory(p_engine)
    box = SecretBox(enc_key)
    try:
        async with p_factory() as p_sess, p_sess.begin():
            existing_provider = await p_sess.get(AiProvider, AiProviderCode.DEEPSEEK)
            if existing_provider is None:
                p_sess.add(
                    AiProvider(
                        provider_code=AiProviderCode.DEEPSEEK,
                        enabled=True,
                        api_key_ciphertext=box.encrypt(
                            "sk-test-fake-key-for-unit-only-1234",
                            aad=build_provider_key_aad(AiProviderCode.DEEPSEEK, tenant_id=None),
                        ),
                        key_last4="1234",
                        dev_base_url=None,
                    )
                )
            else:
                existing_provider.enabled = True
            await p_sess.flush()

            model_row = (
                await p_sess.execute(
                    select(AiModel).where(
                        AiModel.provider_code == AiProviderCode.DEEPSEEK,
                        AiModel.model_name == "deepseek-chat",
                    )
                )
            ).scalar_one_or_none()
            if model_row is None:
                model_row = AiModel(
                    id=uuid4(),
                    provider_code=AiProviderCode.DEEPSEEK,
                    model_name="deepseek-chat",
                    display_name="DeepSeek 考核提取模型",
                    enabled=True,
                )
                p_sess.add(model_row)
                await p_sess.flush()

            route = await p_sess.get(AiPlatformSceneRoute, AiScene.ASSESSMENT_EXTRACT)
            if route is None:
                p_sess.add(
                    AiPlatformSceneRoute(
                        scene=AiScene.ASSESSMENT_EXTRACT,
                        primary_model_id=model_row.id,
                        backup_model_id=None,
                        prompt_version="v1",
                    )
                )
    finally:
        await p_engine.dispose()


def test_assessment_formula_6step_lifecycle_approval_immutability_and_revision(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """全链路验证 INV-1..INV-5：文档绑定、AI 提取与脱敏、确认/编辑失效、样本试算、双人审批防篡改与永久锁定。"""
    storage_root = tmp_path / "files"
    storage_root.mkdir()
    signing_key = secrets.token_hex(32)
    enc_key = generate_encryption_key()
    base_now = datetime(2026, 12, 11, 10, 0, 0, tzinfo=UTC)
    clock_box = [base_now]

    with temporary_platform_database(platform_admin_url) as (_db_name, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        try:
            ta = sample.tenants["A"]
            asyncio.run(_seed_assessment_extract_ai_route(p_url, enc_key=enc_key))

            settings = _make_settings(p_url, signing_key, enc_key, storage_root)
            app = create_app(settings=settings)
            app.dependency_overrides[get_clock] = lambda: lambda: clock_box[0]

            with TestClient(app, base_url="https://testserver") as client:
                admin1_tok = _login_tenant(client, username=ta.initial_admin_username, tenant_id=ta.tenant_id)
                admin1_emp_id, _, _ = asyncio.run(
                    _lookup_admin_ids(
                        p_url,
                        tenant_id=ta.tenant_id,
                        tenant_admin_account_id=ta.initial_admin_account_id,
                    )
                )
                admin2_acc = sample.accounts["王芳"]
                admin2_username = admin2_acc.username
                admin2_emp_id = admin2_acc.employee_ids_by_tenant["A"]

                # 1. 创建考核方案
                r_scheme = client.post(
                    "/api/v1/tenant/assessments/schemes",
                    headers=_auth(admin1_tok),
                    json={
                        "code": "sales_monthly",
                        "name": "销售部月度绩效考核方案",
                        "description": "月度销售额与回款占比考核",
                        "department_id": str(ta.departments["root"]),
                    },
                )
                assert r_scheme.status_code == 201, r_scheme.text
                scheme_id = UUID(r_scheme.json()["id"])

                # 2. 上传包含真实 PII 的 .docx 考核方案并绑定到 2026-12 v1
                docx_bytes = _make_docx_bytes(
                    [
                        (
                            "2026年12月销售部绩效考核方案（联系人 13812345678，"
                            "身份证 110101199001011234，邮箱 hr@example.com）"
                        ),
                        "第一条：销售业绩达成率按实际销售额与目标销售额线性计分，封顶120分，权重60%。",
                        "第二条：回款占比按回款金额占开票金额比例分四档计分，权重40%。",
                    ]
                )
                staged_file_id = _upload_staged_file_via_multipart(
                    client,
                    token=admin1_tok,
                    filename="2026_12_sales_scheme.docx",
                    content=docx_bytes,
                    declared_mime_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                )
                r_ver = client.post(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/versions",
                    headers=_auth(admin1_tok),
                    json={
                        "effective_month": "2026-12",
                        "source_file_id": str(staged_file_id),
                    },
                )
                assert r_ver.status_code == 201, r_ver.text
                v1 = r_ver.json()
                v1_id = UUID(v1["id"])
                assert v1["version_no"] == 1
                assert v1["status"] == "draft"
                assert v1["source_file_id"] == str(staged_file_id)

                # 验证 StoredFile 已原子绑定为 bound + assessment_formula_version
                async def _assert_file_bound() -> None:
                    p_eng = create_platform_engine(p_url)
                    p_fac = create_platform_session_factory(p_eng)
                    try:
                        async with (
                            p_fac() as p_s,
                            open_tenant_session(ta.tenant_id, platform_session=p_s, now=base_now) as t_s,
                        ):
                            sf = await t_s.get(StoredFile, staged_file_id)
                            assert sf is not None
                            assert sf.status == FileStatus.BOUND.value
                            assert sf.bound_object_type == "assessment_formula_version"
                            assert sf.bound_object_id == str(v1_id)
                    finally:
                        await p_eng.dispose()

                asyncio.run(_assert_file_bound())

                # 3. 触发异步 AI 提取（经 tenant_outbox -> outbox_relay -> Procrastinate worker）
                r_ext = client.post(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/versions/{v1_id}/extract",
                    headers=_auth(admin1_tok),
                    json={"expected_row_version": v1["row_version"]},
                )
                assert r_ext.status_code == 202, r_ext.text
                assert r_ext.json()["status"] == "extracting"

                async def _relay_and_drain() -> None:
                    import_task_modules()
                    p_eng = create_platform_engine(p_url)
                    p_fac = create_platform_session_factory(p_eng)
                    pool = TenantEnginePool()
                    try:
                        relay_res = await relay_tenant_outbox(ta.tenant_id, p_fac, engine_pool=pool)
                        assert relay_res.relayed_count >= 1
                    finally:
                        await pool.dispose_all()
                        await p_eng.dispose()
                    await drain_queued_tasks_once(
                        p_url,
                        file_storage_root=storage_root,
                        secret_box=SecretBox(enc_key),
                        app_env=AppEnv.TEST,
                    )

                asyncio.run(_relay_and_drain())

                r_v1_after = client.get(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/versions/{v1_id}",
                    headers=_auth(admin1_tok),
                )
                assert r_v1_after.status_code == 200, r_v1_after.text
                v1 = r_v1_after.json()
                assert v1["status"] == "pending_confirmation"
                assert v1["definition_hash"]
                assert len(v1["definition_hash"]) == 64
                assert v1["confirmed_metric_codes"] == []
                assert v1["trial_passed"] is False
                extracted_metrics = v1["formula_definition"]["metrics"]
                assert len(extracted_metrics) == 2
                for metric in extracted_metrics:
                    assert metric["source_excerpt"]
                    assert metric["source_excerpt"].strip()
                    # 确保外发脱敏生效：PII 未原样透传给模型或回流进原文摘录
                    assert "13812345678" not in metric["source_excerpt"]
                    assert "110101199001011234" not in metric["source_excerpt"]

                # 3b. 直接用自定义 FunctionModel 断言：GatewayModel 外发消息零 PII，且缺 source_excerpt 必被拒绝
                captured_egress_texts: list[str] = []

                async def _verify_gateway_egress_and_excerpt_rejection() -> None:
                    p_eng = create_platform_engine(p_url)
                    p_fac = create_platform_session_factory(p_eng)
                    try:
                        async with p_fac() as p_s:
                            admin1_acc = (
                                await p_s.execute(
                                    select(PlatformAccount.id).where(
                                        PlatformAccount.username == ta.initial_admin_username
                                    )
                                )
                            ).scalar_one()

                        def _bad_excerpt_fn(messages: Sequence[ModelMessage], info: AgentInfo) -> ModelResponse:
                            for m in messages:
                                if isinstance(m, ModelRequest):
                                    captured_egress_texts.extend(
                                        part.content
                                        for part in m.parts
                                        if isinstance(part, UserPromptPart) and isinstance(part.content, str)
                                    )
                            bad_def = json.loads(json.dumps(v1["formula_definition"]))
                            bad_def["metrics"][0]["source_excerpt"] = "   "
                            tool_name = info.output_tools[0].name if info.output_tools else "final_result"
                            return ModelResponse(parts=[ToolCallPart(tool_name=tool_name, args=bad_def)])

                        bad_model = FunctionModel(_bad_excerpt_fn)
                        with pytest.raises(Exception, match=r"source_excerpt|不符合规范"):
                            await assessments_service.execute_extract_formula_task(
                                platform_session_factory=p_fac,
                                payload=AssessmentExtractFormulaPayload(
                                    payload_version=1,
                                    tenant_id=ta.tenant_id,
                                    formula_version_id=v1_id,
                                    scheme_id=scheme_id,
                                    initiator_account_id=admin1_acc,
                                    initiator_employee_id=admin1_emp_id,
                                ),
                                storage_root=storage_root,
                                secret_box=SecretBox(enc_key),
                                app_env=AppEnv.TEST,
                                inner_model_builder=lambda _t, _to: (bad_model, None),
                            )
                    finally:
                        await p_eng.dispose()

                asyncio.run(_verify_gateway_egress_and_excerpt_rejection())
                assert captured_egress_texts
                joined_egress = "\n".join(captured_egress_texts)
                assert "13812345678" not in joined_egress
                assert "110101199001011234" not in joined_egress
                assert "hr@example.com" not in joined_egress
                assert "销售业绩达成率" in joined_egress

                # 4. 门禁：未确认且未试算前发起发布必须被拒绝
                # 先补齐第二名租户管理员（先测试仅 1 名租户管理员时也被拒绝）
                # 先把指标全确认并通过试算后，先测单管理员 409 APPROVAL_NO_SECOND_APPROVER
                sample_rows = [
                    {
                        "employee_no": "E001",
                        "department_code": "SALES",
                        "sales_actual": 100.0,
                        "sales_target": 100.0,
                        "collection_amount": 96.0,
                        "invoice_amount": 100.0,
                    }
                ]
                # 销售 100/100 -> 100 分 * 0.6 = 60；回款 96/100 -> 100 分 * 0.4 = 40；总分 = 100.0
                # 4a) 仅确认第 1 条指标时试算匹配，仍不得解锁 trial_passed
                r_c1 = client.post(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/versions/{v1_id}/confirm-metrics",
                    headers=_auth(admin1_tok),
                    json={"expected_row_version": v1["row_version"], "metric_codes": ["sales_achievement"]},
                )
                assert r_c1.status_code == 200, r_c1.text
                v1 = r_c1.json()
                assert v1["confirmed_metric_codes"] == ["sales_achievement"]
                assert v1["all_metrics_confirmed"] is False

                r_trial_unconfirmed = client.post(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/versions/{v1_id}/trial-run",
                    headers=_auth(admin1_tok),
                    json={
                        "expected_row_version": v1["row_version"],
                        "sample_rows": sample_rows,
                        "expectations": [{"employee_no": "E001", "expected_total_score": 100.0}],
                    },
                )
                assert r_trial_unconfirmed.status_code == 200, r_trial_unconfirmed.text
                assert r_trial_unconfirmed.json()["all_expectations_passed"] is True
                assert r_trial_unconfirmed.json()["all_metrics_confirmed"] is False
                assert r_trial_unconfirmed.json()["trial_passed"] is False
                assert r_trial_unconfirmed.json()["status"] == "pending_confirmation"
                cur_rv = r_trial_unconfirmed.json()["row_version"]

                # 4b) 确认剩余指标
                r_c2 = client.post(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/versions/{v1_id}/confirm-metrics",
                    headers=_auth(admin1_tok),
                    json={"expected_row_version": cur_rv, "metric_codes": ["collection_ratio"]},
                )
                assert r_c2.status_code == 200, r_c2.text
                v1 = r_c2.json()
                assert v1["all_metrics_confirmed"] is True

                # 4c) 标准答案不匹配 -> trial_passed=False
                r_trial_bad = client.post(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/versions/{v1_id}/trial-run",
                    headers=_auth(admin1_tok),
                    json={
                        "expected_row_version": v1["row_version"],
                        "sample_rows": sample_rows,
                        "expectations": [{"employee_no": "E001", "expected_total_score": 88.88}],
                    },
                )
                assert r_trial_bad.status_code == 200, r_trial_bad.text
                assert r_trial_bad.json()["all_expectations_passed"] is False
                assert r_trial_bad.json()["trial_passed"] is False
                assert r_trial_bad.json()["status"] == "pending_confirmation"
                cur_rv = r_trial_bad.json()["row_version"]

                # 4d) 标准答案匹配 -> trial_passed=True + status=ready_for_approval
                r_trial_ok = client.post(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/versions/{v1_id}/trial-run",
                    headers=_auth(admin1_tok),
                    json={
                        "expected_row_version": cur_rv,
                        "sample_rows": sample_rows,
                        "expectations": [
                            {
                                "employee_no": "E001",
                                "expected_total_score": 100.0,
                                "expected_metrics": [
                                    {"metric_code": "sales_achievement", "expected_final_score": 100.0},
                                    {"metric_code": "collection_ratio", "expected_final_score": 100.0},
                                ],
                            }
                        ],
                    },
                )
                assert r_trial_ok.status_code == 200, r_trial_ok.text
                assert r_trial_ok.json()["trial_passed"] is True
                assert r_trial_ok.json()["status"] == "ready_for_approval"
                cur_rv = r_trial_ok.json()["row_version"]

                # 5. 编辑指标自动失效该指标确认且重置试算（INV-4 防 TOCTOU）
                edited_def = json.loads(json.dumps(v1["formula_definition"]))
                edited_def["metrics"][0]["weight"] = 0.7
                edited_def["metrics"][1]["weight"] = 0.3
                r_patch = client.patch(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/versions/{v1_id}",
                    headers=_auth(admin1_tok),
                    json={"expected_row_version": cur_rv, "formula_definition": edited_def},
                )
                assert r_patch.status_code == 200, r_patch.text
                v1 = r_patch.json()
                assert v1["confirmed_metric_codes"] == []
                assert v1["trial_passed"] is False
                assert v1["trial_passed_hash"] is None
                assert v1["status"] == "pending_confirmation"

                # 确认第 1 条并仅改第 1 条，确保未改动的第 2 条确认不受波及
                r_c_both = client.post(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/versions/{v1_id}/confirm-metrics",
                    headers=_auth(admin1_tok),
                    json={
                        "expected_row_version": v1["row_version"],
                        "metric_codes": ["sales_achievement", "collection_ratio"],
                    },
                )
                assert r_c_both.status_code == 200, r_c_both.text
                v1 = r_c_both.json()
                edited_only_m1 = json.loads(json.dumps(v1["formula_definition"]))
                edited_only_m1["metrics"][0]["name"] = "销售业绩核心达成率"
                r_patch2 = client.patch(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/versions/{v1_id}",
                    headers=_auth(admin1_tok),
                    json={"expected_row_version": v1["row_version"], "formula_definition": edited_only_m1},
                )
                assert r_patch2.status_code == 200, r_patch2.text
                v1 = r_patch2.json()
                assert v1["confirmed_metric_codes"] == ["collection_ratio"]
                assert v1["trial_passed"] is False

                # 补齐确认与试算
                r_reconfirm = client.post(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/versions/{v1_id}/confirm-metrics",
                    headers=_auth(admin1_tok),
                    json={"expected_row_version": v1["row_version"], "metric_codes": ["sales_achievement"]},
                )
                assert r_reconfirm.status_code == 200
                r_trial2 = client.post(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/versions/{v1_id}/trial-run",
                    headers=_auth(admin1_tok),
                    json={
                        "expected_row_version": r_reconfirm.json()["row_version"],
                        "sample_rows": sample_rows,
                        "expectations": [{"employee_no": "E001", "expected_total_score": 100.0}],
                    },
                )
                assert r_trial2.status_code == 200
                assert r_trial2.json()["status"] == "ready_for_approval"
                cur_rv = r_trial2.json()["row_version"]
                v1_hash = r_trial2.json()["definition_hash"]

                # 6a. 单租户管理员时拒绝发起双人审批
                r_pub_single = client.post(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/versions/{v1_id}/request-publish",
                    headers=_auth(admin1_tok),
                    json={"expected_row_version": cur_rv, "reason": "申请发布 12 月考核公式"},
                )
                assert r_pub_single.status_code == 409, r_pub_single.text
                assert r_pub_single.json()["code"] == ErrorCode.APPROVAL_NO_SECOND_APPROVER

                # 补齐第二名可用租户管理员 admin2
                async def _get_admin1_acc() -> UUID:
                    p_eng = create_platform_engine(p_url)
                    p_fac = create_platform_session_factory(p_eng)
                    try:
                        async with p_fac() as p_s:
                            return (
                                await p_s.execute(
                                    select(PlatformAccount.id).where(
                                        PlatformAccount.username == ta.initial_admin_username
                                    )
                                )
                            ).scalar_one()
                    finally:
                        await p_eng.dispose()

                admin1_acc_id = asyncio.run(_get_admin1_acc())
                asyncio.run(
                    _promote_employee_to_tenant_admin(
                        p_url,
                        tenant_id=ta.tenant_id,
                        employee_id=admin2_emp_id,
                        actor_account_id=admin1_acc_id,
                        actor_employee_id=admin1_emp_id,
                        now=base_now - timedelta(days=2),
                    )
                )
                admin2_tok = _login_tenant(client, username=admin2_username, tenant_id=ta.tenant_id)

                # 6b. 发起双人高危审批 -> pending_approval（禁止直接编辑 & 禁止自审）
                r_pub_req = client.post(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/versions/{v1_id}/request-publish",
                    headers=_auth(admin1_tok),
                    json={"expected_row_version": cur_rv, "reason": "已完成确认与试算，申请发布 12 月公式"},
                )
                assert r_pub_req.status_code == 201, r_pub_req.text
                approval_1 = r_pub_req.json()
                assert approval_1["action"] == ApprovalAction.PUBLISH_ASSESSMENT_FORMULA.value
                assert approval_1["mode"] == "tenant_dual"
                assert approval_1["payload"]["expected_definition_hash"] == v1_hash

                # 审批中直接编辑必须被拦截
                r_edit_locked = client.patch(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/versions/{v1_id}",
                    headers=_auth(admin1_tok),
                    json={"expected_row_version": cur_rv + 1, "formula_definition": edited_only_m1},
                )
                assert r_edit_locked.status_code == 409
                assert r_edit_locked.json()["code"] == ErrorCode.ASSESSMENT_STATE_CONFLICT

                # 自审拦截（403 APPROVAL_SELF_REVIEW）
                r_self = client.post(
                    f"/api/v1/tenant/approvals/{approval_1['approval_id']}/approve",
                    headers=_auth(admin1_tok),
                    json={"version": approval_1["version"], "comment": "尝试自审"},
                )
                assert r_self.status_code == 403, r_self.text
                assert r_self.json()["code"] == ErrorCode.APPROVAL_SELF_REVIEW

                # 发起人撤回 -> 公式解锁回到 ready_for_approval
                r_cancel = client.post(
                    f"/api/v1/tenant/approvals/{approval_1['approval_id']}/cancel",
                    headers=_auth(admin1_tok),
                    json={"version": approval_1["version"]},
                )
                assert r_cancel.status_code == 200, r_cancel.text
                r_v1_unlocked = client.get(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/versions/{v1_id}",
                    headers=_auth(admin1_tok),
                )
                assert r_v1_unlocked.json()["status"] == "ready_for_approval"

                # 6c. 经通用租户审批入口 POST /api/v1/tenant/approvals 发起 + 模拟库内哈希篡改被执行器拦截
                r_pub_via_approvals = client.post(
                    "/api/v1/tenant/approvals",
                    headers=_auth(admin1_tok),
                    json={
                        "action": "publish_assessment_formula",
                        "formula_version_id": str(v1_id),
                        "reason": "经审批中心入口发起发布",
                    },
                )
                assert r_pub_via_approvals.status_code == 201, r_pub_via_approvals.text
                approval_tamper = r_pub_via_approvals.json()

                # 模拟数据库被篡改公式正文
                async def _tamper_formula_in_db(restore_def: dict[str, Any] | None = None) -> None:
                    p_eng = create_platform_engine(p_url)
                    p_fac = create_platform_session_factory(p_eng)
                    try:
                        async with (
                            p_fac() as p_s,
                            open_tenant_session(ta.tenant_id, platform_session=p_s, now=base_now) as t_s,
                        ):
                            if restore_def is None:
                                tampered = json.loads(json.dumps(edited_only_m1))
                                tampered["metrics"][0]["weight"] = 0.99
                                await t_s.execute(
                                    update(AssessmentFormulaVersion)
                                    .where(AssessmentFormulaVersion.id == v1_id)
                                    .values(formula_definition=tampered)
                                )
                            else:
                                await t_s.execute(
                                    update(AssessmentFormulaVersion)
                                    .where(AssessmentFormulaVersion.id == v1_id)
                                    .values(formula_definition=restore_def)
                                )
                            await t_s.commit()
                    finally:
                        await p_eng.dispose()

                asyncio.run(_tamper_formula_in_db())
                r_approve_tamper = client.post(
                    f"/api/v1/tenant/approvals/{approval_tamper['approval_id']}/approve",
                    headers=_auth(admin2_tok),
                    json={"version": approval_tamper["version"], "comment": "复核通过"},
                )
                assert r_approve_tamper.status_code == 200, r_approve_tamper.text
                assert r_approve_tamper.json()["status"] == ApprovalStatus.FAILED.value
                assert "哈希" in (r_approve_tamper.json()["failure_reason"] or "")

                # 审批执行期拦截篡改后，公式安全退回 pending_confirmation（强制人工重新复核试算）；
                # 恢复未被篡改的公式定义并重新试算解锁后，走正常双人审批发布
                asyncio.run(_tamper_formula_in_db(restore_def=edited_only_m1))
                v1_after_fail = client.get(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/versions/{v1_id}",
                    headers=_auth(admin1_tok),
                ).json()
                assert v1_after_fail["status"] == "pending_confirmation"
                r_re_trial = client.post(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/versions/{v1_id}/trial-run",
                    headers=_auth(admin1_tok),
                    json={
                        "expected_row_version": v1_after_fail["row_version"],
                        "sample_rows": sample_rows,
                        "expectations": [{"employee_no": "E001", "expected_total_score": 100.0}],
                    },
                )
                assert r_re_trial.status_code == 200, r_re_trial.text
                v1_ready = r_re_trial.json()
                assert v1_ready["status"] == "ready_for_approval"

                r_pub_final = client.post(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/versions/{v1_id}/request-publish",
                    headers=_auth(admin1_tok),
                    json={"expected_row_version": v1_ready["row_version"], "reason": "正式发布 12 月考核公式 v1"},
                )
                assert r_pub_final.status_code == 201, r_pub_final.text
                approval_ok = r_pub_final.json()

                r_approve_ok = client.post(
                    f"/api/v1/tenant/approvals/{approval_ok['approval_id']}/approve",
                    headers=_auth(admin2_tok),
                    json={"version": approval_ok["version"], "comment": "核对试算与指标无误，批准发布"},
                )
                assert r_approve_ok.status_code == 200, r_approve_ok.text
                assert r_approve_ok.json()["status"] == ApprovalStatus.EXECUTED.value

                v1_pub = client.get(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/versions/{v1_id}",
                    headers=_auth(admin1_tok),
                ).json()
                assert v1_pub["status"] == "published"
                assert v1_pub["published_at"] is not None
                assert v1_pub["published_approval_id"] == approval_ok["approval_id"]
                assert v1_pub["published_by_name"] == "王芳"

                # 验证平台 + 租户双写审计
                async def _assert_dual_audit() -> None:
                    p_eng = create_platform_engine(p_url)
                    p_fac = create_platform_session_factory(p_eng)
                    try:
                        async with (
                            p_fac() as p_s,
                            open_tenant_session(ta.tenant_id, platform_session=p_s, now=base_now) as t_s,
                        ):
                            p_audit = (
                                await p_s.execute(
                                    select(PlatformAuditLog).where(
                                        PlatformAuditLog.action == AuditAction.HIGH_RISK_APPROVAL_EXECUTED.value,
                                        PlatformAuditLog.target_id == approval_ok["approval_id"],
                                    )
                                )
                            ).scalar_one_or_none()
                            t_audit = (
                                await t_s.execute(
                                    select(TenantAuditEvent).where(
                                        TenantAuditEvent.action == TenantAuditAction.ASSESSMENT_FORMULA_PUBLISHED.value,
                                        TenantAuditEvent.target_id == str(v1_id),
                                    )
                                )
                            ).scalar_one_or_none()
                            assert p_audit is not None
                            assert t_audit is not None
                    finally:
                        await p_eng.dispose()

                asyncio.run(_assert_dual_audit())

                # 7. 已发布版本永久不可修改（PATCH / extract / confirm / trial / request-publish 全部 409）
                for method, path, body in (
                    (
                        "PATCH",
                        f"/api/v1/tenant/assessments/schemes/{scheme_id}/versions/{v1_id}",
                        {"expected_row_version": v1_pub["row_version"], "formula_definition": edited_only_m1},
                    ),
                    (
                        "POST",
                        f"/api/v1/tenant/assessments/schemes/{scheme_id}/versions/{v1_id}/extract",
                        {"expected_row_version": v1_pub["row_version"]},
                    ),
                    (
                        "POST",
                        f"/api/v1/tenant/assessments/schemes/{scheme_id}/versions/{v1_id}/confirm-metrics",
                        {"expected_row_version": v1_pub["row_version"], "metric_codes": ["sales_achievement"]},
                    ),
                    (
                        "POST",
                        f"/api/v1/tenant/assessments/schemes/{scheme_id}/versions/{v1_id}/trial-run",
                        {
                            "expected_row_version": v1_pub["row_version"],
                            "sample_rows": sample_rows,
                            "expectations": [{"employee_no": "E001", "expected_total_score": 100.0}],
                        },
                    ),
                    (
                        "POST",
                        f"/api/v1/tenant/assessments/schemes/{scheme_id}/versions/{v1_id}/request-publish",
                        {"expected_row_version": v1_pub["row_version"], "reason": "尝试重复发布"},
                    ),
                ):
                    r_imm = client.request(method, path, headers=_auth(admin1_tok), json=body)
                    assert r_imm.status_code == 409, f"{method} {path}: {r_imm.text}"
                    assert r_imm.json()["code"] == ErrorCode.ASSESSMENT_STATE_CONFLICT
                    assert "永久锁定" in r_imm.json()["message"]

                # 8. 新建修订版本 v2：克隆 v1 -> 修改指标 -> Diff 对比 -> 确认试算 -> 双人审批发布 -> v1 superseded
                r_rev = client.post(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/versions/{v1_id}/revisions",
                    headers=_auth(admin1_tok),
                    json={},
                )
                assert r_rev.status_code == 201, r_rev.text
                v2 = r_rev.json()
                v2_id = UUID(v2["id"])
                assert v2["version_no"] == 2
                assert v2["status"] == "pending_confirmation"
                assert v2["confirmed_metric_codes"] == []
                assert v2["trial_passed"] is False

                # 修改 v2：调整 sales_achievement 权重 0.7 -> 0.8，移除 collection_ratio，新增 bonus_metric
                v2_def = json.loads(json.dumps(v2["formula_definition"]))
                v2_def["metrics"] = [
                    {**v2_def["metrics"][0], "weight": 0.8},
                    {
                        "code": "bonus_ratio",
                        "name": "回款奖励占比",
                        "weight": 0.2,
                        "input_columns": ["collection_amount", "invoice_amount"],
                        "steps": [
                            {
                                "op": "ratio",
                                "numerator_column": "collection_amount",
                                "denominator_column": "invoice_amount",
                            },
                            {
                                "op": "piecewise_score",
                                "mode": "step",
                                "bands": [{"min_value": 0.9, "max_value": None, "score": 100.0}],
                                "default_score": 60.0,
                            },
                        ],
                        "source_excerpt": "12月修订版新增回款奖励占比，权重20%。",
                    },
                ]
                r_v2_patch = client.patch(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/versions/{v2_id}",
                    headers=_auth(admin1_tok),
                    json={"expected_row_version": v2["row_version"], "formula_definition": v2_def},
                )
                assert r_v2_patch.status_code == 200, r_v2_patch.text
                v2 = r_v2_patch.json()

                # 自动 Diff 对比 v1
                r_diff = client.get(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/versions/{v2_id}/diff",
                    headers=_auth(admin1_tok),
                )
                assert r_diff.status_code == 200, r_diff.text
                diff_body = r_diff.json()
                assert diff_body["baseline_version_id"] == str(v1_id)
                assert diff_body["added_count"] == 1
                assert diff_body["removed_count"] == 1
                assert diff_body["modified_count"] == 1
                diff_by_code = {it["metric_code"]: it for it in diff_body["items"]}
                assert diff_by_code["bonus_ratio"]["change_type"] == "added"
                assert diff_by_code["collection_ratio"]["change_type"] == "removed"
                assert diff_by_code["sales_achievement"]["change_type"] == "modified"

                # 确认 + 试算 + 双人审批发布 v2
                r_v2_c = client.post(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/versions/{v2_id}/confirm-metrics",
                    headers=_auth(admin1_tok),
                    json={
                        "expected_row_version": v2["row_version"],
                        "metric_codes": ["sales_achievement", "bonus_ratio"],
                    },
                )
                assert r_v2_c.status_code == 200
                r_v2_t = client.post(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/versions/{v2_id}/trial-run",
                    headers=_auth(admin1_tok),
                    json={
                        "expected_row_version": r_v2_c.json()["row_version"],
                        "sample_rows": sample_rows,
                        "expectations": [{"employee_no": "E001", "expected_total_score": 100.0}],
                    },
                )
                assert r_v2_t.status_code == 200
                assert r_v2_t.json()["status"] == "ready_for_approval"

                r_v2_pub_req = client.post(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/versions/{v2_id}/request-publish",
                    headers=_auth(admin1_tok),
                    json={"expected_row_version": r_v2_t.json()["row_version"], "reason": "发布修订版 v2"},
                )
                assert r_v2_pub_req.status_code == 201
                app_v2 = r_v2_pub_req.json()

                r_v2_approve = client.post(
                    f"/api/v1/tenant/approvals/{app_v2['approval_id']}/approve",
                    headers=_auth(admin2_tok),
                    json={"version": app_v2["version"], "comment": "同意发布 v2 替代 v1"},
                )
                assert r_v2_approve.status_code == 200
                assert r_v2_approve.json()["status"] == ApprovalStatus.EXECUTED.value
                assert r_v2_approve.json()["execution_result"]["superseded_version_no"] == 1

                # v2 为 published，v1 原子流转为 superseded 且仍然永久不可修改
                v2_final = client.get(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/versions/{v2_id}",
                    headers=_auth(admin1_tok),
                ).json()
                v1_final = client.get(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/versions/{v1_id}",
                    headers=_auth(admin1_tok),
                ).json()
                assert v2_final["status"] == "published"
                assert v1_final["status"] == "superseded"
                assert v2_final["published_by_name"] == "王芳"
                assert v1_final["published_by_name"] == "王芳"

                # 验证列表接口返回 published 与 superseded 版本的真实发布人（批准人），
                # 且不依赖 approval:request:read 权限
                versions_list_body = client.get(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/versions",
                    headers=_auth(admin1_tok),
                ).json()
                by_ver_id = {it["id"]: it for it in versions_list_body["items"]}
                assert by_ver_id[str(v2_id)]["published_by_name"] == "王芳"
                assert by_ver_id[str(v1_id)]["published_by_name"] == "王芳"

                r_readonly_role = client.post(
                    "/api/v1/tenant/roles",
                    headers=_auth(admin1_tok),
                    json={
                        "code": "scheme_viewer_no_approval",
                        "name": "仅方案查看者",
                        "permission_codes": ["assessment:scheme:read"],
                        "data_scope": {"type": "all"},
                    },
                )
                assert r_readonly_role.status_code == 201, r_readonly_role.text
                viewer_user = sample.accounts["赵磊"]
                viewer_emp_id = str(viewer_user.employee_ids_by_tenant["A"])
                r_assign_viewer = client.post(
                    "/api/v1/tenant/roles/assignments",
                    headers=_auth(admin1_tok),
                    json={
                        "employee_id": viewer_emp_id,
                        "role_id": r_readonly_role.json()["role_id"],
                        "department_id": str(ta.departments["root"]),
                    },
                )
                assert r_assign_viewer.status_code == 201, r_assign_viewer.text
                r_grant_viewer = client.put(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/collaborators",
                    headers=_auth(admin1_tok),
                    json={
                        "expected_collaborators_version": 1,
                        "grants": [
                            {
                                "grantee_type": "employee",
                                "grantee_id": viewer_emp_id,
                                "access_level": "read",
                            }
                        ],
                    },
                )
                assert r_grant_viewer.status_code == 200, r_grant_viewer.text
                viewer_tok = _login_tenant(client, username=viewer_user.username, tenant_id=ta.tenant_id)
                viewer_versions = client.get(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/versions",
                    headers=_auth(viewer_tok),
                )
                assert viewer_versions.status_code == 200, viewer_versions.text
                viewer_by_id = {it["id"]: it for it in viewer_versions.json()["items"]}
                assert viewer_by_id[str(v2_id)]["published_by_name"] == "王芳"
                assert viewer_by_id[str(v1_id)]["published_by_name"] == "王芳"
                viewer_v1_detail = client.get(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/versions/{v1_id}",
                    headers=_auth(viewer_tok),
                )
                assert viewer_v1_detail.status_code == 200, viewer_v1_detail.text
                assert viewer_v1_detail.json()["published_by_name"] == "王芳"
                r_edit_sup = client.patch(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/versions/{v1_id}",
                    headers=_auth(admin1_tok),
                    json={"expected_row_version": v1_final["row_version"], "formula_definition": edited_only_m1},
                )
                assert r_edit_sup.status_code == 409
                assert "永久锁定" in r_edit_sup.json()["message"]
        finally:
            asyncio.run(cleanup_golden_sample(sample))


def test_assessment_object_access_collaborators_sod_service_account_and_support_guards(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """验证对象级协作者 read/edit、部门含下级协作者、SoD 职责分离、服务账号与排障会话 403 护栏。"""
    assert is_service_account_forbidden_permission(ASSESSMENT_SCHEME_MANAGE) is True
    assert is_service_account_forbidden_permission(ASSESSMENT_FORMULA_EDIT) is True
    assert is_service_account_forbidden_permission(ASSESSMENT_FORMULA_PUBLISH_REQUEST) is True
    assert is_service_account_forbidden_permission(ASSESSMENT_SCHEME_READ) is False

    storage_root = tmp_path / "files"
    storage_root.mkdir()
    signing_key = secrets.token_hex(32)
    enc_key = generate_encryption_key()
    base_now = datetime(2026, 12, 11, 11, 0, 0, tzinfo=UTC)

    with temporary_platform_database(platform_admin_url) as (_db_name, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        try:
            ta = sample.tenants["A"]
            settings = _make_settings(p_url, signing_key, enc_key, storage_root)
            app = create_app(settings=settings)
            app.dependency_overrides[get_clock] = lambda: lambda: base_now

            with TestClient(app, base_url="https://testserver") as client:
                admin1_tok = _login_tenant(client, username=ta.initial_admin_username, tenant_id=ta.tenant_id)
                admin1_emp_id, plat_admin_acc_id, plat_admin_username = asyncio.run(
                    _lookup_admin_ids(
                        p_url,
                        tenant_id=ta.tenant_id,
                        tenant_admin_account_id=ta.initial_admin_account_id,
                    )
                )
                root_id = ta.departments["root"]
                dept_east_id = ta.departments["east"]
                dept_sales1_id = ta.departments["sales_1"]

                admin2_acc = sample.accounts["王芳"]
                editor_acc = sample.accounts["张明"]
                reader_acc = sample.accounts["李华"]
                outsider_acc = sample.accounts["赵磊"]
                pub_acc = sample.accounts["陈静"]

                # 补齐第二名租户管理员（王芳）以支持双人审批
                asyncio.run(
                    _promote_employee_to_tenant_admin(
                        p_url,
                        tenant_id=ta.tenant_id,
                        employee_id=admin2_acc.employee_ids_by_tenant["A"],
                        actor_account_id=ta.initial_admin_account_id,
                        actor_employee_id=admin1_emp_id,
                        now=base_now - timedelta(days=2),
                    )
                )
                admin2_tok = _login_tenant(client, username=admin2_acc.username, tenant_id=ta.tenant_id)

                # 为成员配置不同角色：
                # 1) editor_role: scheme:read + formula:edit
                # 2) publisher_role: scheme:read + formula:publish_request + approval:request:read（SoD 职责分离）
                r_role_edit = client.post(
                    "/api/v1/tenant/roles",
                    headers=_auth(admin1_tok),
                    json={
                        "code": "formula_editor",
                        "name": "公式编辑员",
                        "data_scope": {"type": "all"},
                        "permission_codes": [ASSESSMENT_SCHEME_READ, ASSESSMENT_FORMULA_EDIT, FILE_ITEM_UPLOAD],
                    },
                )
                assert r_role_edit.status_code == 201, r_role_edit.text
                editor_role_id = r_role_edit.json()["role_id"]

                r_role_pub = client.post(
                    "/api/v1/tenant/roles",
                    headers=_auth(admin1_tok),
                    json={
                        "code": "formula_publisher",
                        "name": "公式发布申请员",
                        "data_scope": {"type": "all"},
                        "permission_codes": [
                            ASSESSMENT_SCHEME_READ,
                            ASSESSMENT_FORMULA_PUBLISH_REQUEST,
                            APPROVAL_REQUEST_READ,
                        ],
                    },
                )
                assert r_role_pub.status_code == 201, r_role_pub.text
                pub_role_id = r_role_pub.json()["role_id"]

                # 配置职责分离规则（SoD）：禁止同一人同时拥有 formula:edit 与 formula:publish_request
                r_sod = client.post(
                    "/api/v1/tenant/grants/sod-rules",
                    headers=_auth(admin1_tok),
                    json={
                        "name": "公式编辑与发布申请职责分离",
                        "description": "公式编写人与发布申请发起人分离",
                        "permission_code_a": ASSESSMENT_FORMULA_EDIT,
                        "permission_code_b": ASSESSMENT_FORMULA_PUBLISH_REQUEST,
                    },
                )
                assert r_sod.status_code == 201, r_sod.text

                # 分配角色：
                # - 张明 (editor_collab): formula_editor
                # - 李华 (reader_collab): formula_editor（后续只授对象级 read，验证被对象级只读拦截）
                # - 赵磊 (outsider): formula_editor（未授对象级协作者，必须 404）
                # - 陈静 (publisher_sod): formula_publisher（只持有 publish_request，无 edit）
                for emp_id, rid in (
                    (editor_acc.employee_ids_by_tenant["A"], editor_role_id),
                    (reader_acc.employee_ids_by_tenant["A"], editor_role_id),
                    (outsider_acc.employee_ids_by_tenant["A"], editor_role_id),
                    (pub_acc.employee_ids_by_tenant["A"], pub_role_id),
                ):
                    r_asgn = client.post(
                        "/api/v1/tenant/roles/assignments",
                        headers=_auth(admin1_tok),
                        json={"employee_id": str(emp_id), "role_id": rid, "department_id": str(root_id)},
                    )
                    assert r_asgn.status_code == 201, r_asgn.text

                # 验证 SoD 拦截：禁止同时给张明授予 formula_publisher
                r_sod_block = client.post(
                    "/api/v1/tenant/roles/assignments",
                    headers=_auth(admin1_tok),
                    json={
                        "employee_id": str(editor_acc.employee_ids_by_tenant["A"]),
                        "role_id": pub_role_id,
                        "department_id": str(root_id),
                    },
                )
                assert r_sod_block.status_code == 409, r_sod_block.text
                assert r_sod_block.json()["code"] == ErrorCode.SOD_CONFLICT

                # admin1 创建归属于 sales_1 部门的考核方案
                r_scheme = client.post(
                    "/api/v1/tenant/assessments/schemes",
                    headers=_auth(admin1_tok),
                    json={
                        "code": "a1_sales_scheme",
                        "name": "华东分部月度考核方案",
                        "department_id": str(dept_sales1_id),
                    },
                )
                assert r_scheme.status_code == 201, r_scheme.text
                scheme_id = UUID(r_scheme.json()["id"])

                editor_tok = _login_tenant(client, username=editor_acc.username, tenant_id=ta.tenant_id)
                reader_tok = _login_tenant(client, username=reader_acc.username, tenant_id=ta.tenant_id)
                outsider_tok = _login_tenant(client, username=outsider_acc.username, tenant_id=ta.tenant_id)
                pub_tok = _login_tenant(client, username=pub_acc.username, tenant_id=ta.tenant_id)

                # 未授权前：outsider / reader / editor 均看不见该方案（列表为空且详情 404）
                r_out_list = client.get("/api/v1/tenant/assessments/schemes", headers=_auth(outsider_tok))
                assert r_out_list.json()["total"] == 0
                r_out_get0 = client.get(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}",
                    headers=_auth(outsider_tok),
                )
                assert r_out_get0.status_code == 404

                # 配置对象级协作者：editor_collab=edit, reader_collab=read, publisher_sod=read
                r_collab = client.put(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/collaborators",
                    headers=_auth(admin1_tok),
                    json={
                        "expected_collaborators_version": 1,
                        "grants": [
                            {
                                "grantee_type": "employee",
                                "grantee_id": str(editor_acc.employee_ids_by_tenant["A"]),
                                "access_level": "edit",
                            },
                            {
                                "grantee_type": "employee",
                                "grantee_id": str(reader_acc.employee_ids_by_tenant["A"]),
                                "access_level": "read",
                            },
                            {
                                "grantee_type": "employee",
                                "grantee_id": str(pub_acc.employee_ids_by_tenant["A"]),
                                "access_level": "read",
                            },
                        ],
                    },
                )
                assert r_collab.status_code == 200, r_collab.text
                assert len(r_collab.json()["grants"]) == 3

                # outsider 仍为 404
                r_out_get1 = client.get(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}",
                    headers=_auth(outsider_tok),
                )
                assert r_out_get1.status_code == 404

                # reader_collab 可读（can_edit=False），写操作返回 403 PERMISSION_DENIED
                r_reader_get = client.get(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}",
                    headers=_auth(reader_tok),
                )
                assert r_reader_get.status_code == 200
                assert r_reader_get.json()["can_edit"] is False
                r_reader_write = client.post(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/versions",
                    headers=_auth(reader_tok),
                    json={"effective_month": "2026-12"},
                )
                assert r_reader_write.status_code == 403
                assert r_reader_write.json()["code"] == ErrorCode.PERMISSION_DENIED

                # editor_collab（edit 协作者）可创建、确认并试算公式
                simple_formula = {
                    "formula_code": "a1_sales_scheme",
                    "version": 1,
                    "name": "华东分部 12 月考核",
                    "effective_month": "2026-12",
                    "inputs": [
                        {"column_name": "employee_no", "label": "工号", "data_type": "string"},
                        {"column_name": "department_code", "label": "部门", "data_type": "string"},
                        {"column_name": "sales_actual", "label": "实际", "data_type": "float"},
                        {"column_name": "sales_target", "label": "目标", "data_type": "float"},
                    ],
                    "metrics": [
                        {
                            "code": "sales_rate",
                            "name": "销售达成率",
                            "weight": 1.0,
                            "input_columns": ["sales_actual", "sales_target"],
                            "steps": [
                                {
                                    "op": "achievement_rate",
                                    "actual_column": "sales_actual",
                                    "target_column": "sales_target",
                                },
                                {
                                    "op": "piecewise_score",
                                    "mode": "step",
                                    "bands": [{"min_value": 1.0, "max_value": None, "score": 100.0}],
                                    "default_score": 60.0,
                                },
                            ],
                            "source_excerpt": "达到100%得100分，否则60分。",
                        }
                    ],
                }
                r_ed_create = client.post(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/versions",
                    headers=_auth(editor_tok),
                    json={"effective_month": "2026-12", "formula_definition": simple_formula},
                )
                assert r_ed_create.status_code == 201, r_ed_create.text
                ver_id = UUID(r_ed_create.json()["id"])

                r_ed_conf = client.post(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/versions/{ver_id}/confirm-metrics",
                    headers=_auth(editor_tok),
                    json={"expected_row_version": 1, "metric_codes": ["sales_rate"]},
                )
                assert r_ed_conf.status_code == 200
                r_ed_trial = client.post(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/versions/{ver_id}/trial-run",
                    headers=_auth(editor_tok),
                    json={
                        "expected_row_version": r_ed_conf.json()["row_version"],
                        "sample_rows": [
                            {
                                "employee_no": "E100",
                                "department_code": "A1",
                                "sales_actual": 120.0,
                                "sales_target": 100.0,
                            }
                        ],
                        "expectations": [{"employee_no": "E100", "expected_total_score": 100.0}],
                    },
                )
                assert r_ed_trial.status_code == 200
                assert r_ed_trial.json()["status"] == "ready_for_approval"

                # editor_collab 无 publish_request -> 403；职责分离的 publisher_sod 发起发布 -> admin2 批准
                r_ed_pub_denied = client.post(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/versions/{ver_id}/request-publish",
                    headers=_auth(editor_tok),
                    json={"expected_row_version": r_ed_trial.json()["row_version"], "reason": "编辑员越权发起发布"},
                )
                assert r_ed_pub_denied.status_code == 403

                r_sod_pub = client.post(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/versions/{ver_id}/request-publish",
                    headers=_auth(pub_tok),
                    json={"expected_row_version": r_ed_trial.json()["row_version"], "reason": "职责分离发布申请"},
                )
                assert r_sod_pub.status_code == 201, r_sod_pub.text
                sod_approval = r_sod_pub.json()

                r_admin2_ok = client.post(
                    f"/api/v1/tenant/approvals/{sod_approval['approval_id']}/approve",
                    headers=_auth(admin2_tok),
                    json={"version": sod_approval["version"], "comment": "独立复核通过"},
                )
                assert r_admin2_ok.status_code == 200, r_admin2_ok.text
                assert r_admin2_ok.json()["status"] == ApprovalStatus.EXECUTED.value

                # 部门级含下级协作者授权验证：给华东大区 (east) 授予含下级 read，则 sales_2 下的赵磊变为可读（不可写）
                r_dept_collab = client.put(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/collaborators",
                    headers=_auth(admin1_tok),
                    json={
                        "expected_collaborators_version": 2,
                        "grants": [
                            {
                                "grantee_type": "department",
                                "grantee_id": str(dept_east_id),
                                "include_descendants": True,
                                "access_level": "read",
                            }
                        ],
                    },
                )
                assert r_dept_collab.status_code == 200
                r_out_now = client.get(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}",
                    headers=_auth(outsider_tok),
                )
                assert r_out_now.status_code == 200
                assert r_out_now.json()["can_edit"] is False

                # 服务账号 403 护栏（零 500）：创建只读服务账号并验证写/审批端点一律 403 PERMISSION_DENIED
                r_sa_role = client.post(
                    "/api/v1/tenant/roles",
                    headers=_auth(admin1_tok),
                    json={
                        "code": "sa_assessment_ro",
                        "name": "服务账号只读考核方案",
                        "data_scope": {"type": "all"},
                        "permission_codes": [ASSESSMENT_SCHEME_READ, ORG_DEPARTMENT_READ],
                    },
                )
                assert r_sa_role.status_code == 201, r_sa_role.text
                r_sa = client.post(
                    "/api/v1/tenant/service-accounts",
                    headers=_auth(admin1_tok),
                    json={
                        "code": "sa_assess_guard",
                        "name": "考核只读集成账号",
                        "primary_department_id": str(root_id),
                    },
                )
                assert r_sa.status_code == 201, r_sa.text
                sa_id = r_sa.json()["id"]
                r_sa_asgn = client.patch(
                    f"/api/v1/tenant/service-accounts/{sa_id}",
                    headers=_auth(admin1_tok),
                    json={
                        "expected_version": 1,
                        "name": "考核只读集成账号",
                        "primary_department_id": str(root_id),
                        "role_assignments": [{"role_id": r_sa_role.json()["role_id"], "department_id": str(root_id)}],
                    },
                )
                assert r_sa_asgn.status_code == 200, r_sa_asgn.text
                r_sa_key = client.post(
                    f"/api/v1/tenant/service-accounts/{sa_id}/keys",
                    headers=_auth(admin1_tok),
                    json={"name": "测试密钥", "allowed_cidrs": [], "expires_at": None},
                )
                assert r_sa_key.status_code == 201, r_sa_key.text
                sa_headers = _auth(r_sa_key.json()["raw_key"])

                # 服务账号调用写接口与审批接口一律 403 PERMISSION_DENIED
                for method, path, body in (
                    (
                        "POST",
                        "/api/v1/tenant/assessments/schemes",
                        {"code": "sa_blocked", "name": "应被拦截", "department_id": str(root_id)},
                    ),
                    (
                        "POST",
                        f"/api/v1/tenant/assessments/schemes/{scheme_id}/versions",
                        {"effective_month": "2027-01"},
                    ),
                    (
                        "POST",
                        f"/api/v1/tenant/assessments/schemes/{scheme_id}/versions/{ver_id}/request-publish",
                        {"expected_row_version": 1, "reason": "服务账号禁止发起发布"},
                    ),
                ):
                    r_sa_resp = client.request(method, path, headers=sa_headers, json=body)
                    assert r_sa_resp.status_code == 403, f"{method} {path}: {r_sa_resp.text}"
                    assert r_sa_resp.json()["code"] == ErrorCode.PERMISSION_DENIED

                # 排障会话 403 写护栏 + 部门域只读验证
                plat_tok = _login_platform(client, username=plat_admin_username)
                r_sup_grant = client.post(
                    "/api/v1/tenant/support-access",
                    headers=_auth(admin1_tok),
                    json={
                        "platform_admin_account_id": str(plat_admin_acc_id),
                        "permission_codes": [ASSESSMENT_SCHEME_READ],
                        "department_ids": [str(dept_sales1_id)],
                        "max_field_level": "mask",
                        "expires_at": (base_now + timedelta(hours=1)).isoformat(),
                        "reason": "排查华东考核方案只读权限",
                    },
                )
                assert r_sup_grant.status_code == 201, r_sup_grant.text
                grant_id = r_sup_grant.json()["grant_id"]
                r_sup_enter = client.post(
                    "/api/v1/session/support",
                    headers=_auth(plat_tok),
                    json={"grant_id": grant_id},
                )
                assert r_sup_enter.status_code == 200, r_sup_enter.text
                sup_tok = r_sup_enter.json()["access_token"]

                # 排障会话可读 A1 部门的方案（can_edit=False），写操作全部 403
                r_sup_get = client.get(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}",
                    headers=_auth(sup_tok),
                )
                assert r_sup_get.status_code == 200, r_sup_get.text
                assert r_sup_get.json()["can_edit"] is False

                r_sup_write = client.post(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/versions",
                    headers=_auth(sup_tok),
                    json={"effective_month": "2027-02"},
                )
                assert r_sup_write.status_code == 403
                assert r_sup_write.json()["code"] == ErrorCode.PERMISSION_DENIED
        finally:
            asyncio.run(cleanup_golden_sample(sample))


def test_assessment_scoped_manager_isolation_and_domain_deny_enforcement(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """回归测试（Blocker 1）：仅在财务部拥有 scheme:manage 的管理者绝不越域编辑/发布华东未共享方案，
    但可正常查看与协作已通过 object_grants 显式共享的华东方案，且不可绕过同域 publish_request 拒绝规则。
    """
    storage_root = tmp_path / "files"
    storage_root.mkdir()
    signing_key = secrets.token_hex(32)
    enc_key = generate_encryption_key()
    base_now = datetime(2026, 12, 12, 10, 0, 0, tzinfo=UTC)

    with temporary_platform_database(platform_admin_url) as (_db_name, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        try:
            ta = sample.tenants["A"]
            settings = _make_settings(p_url, signing_key, enc_key, storage_root)
            app = create_app(settings=settings)
            app.dependency_overrides[get_clock] = lambda: lambda: base_now

            with TestClient(app, base_url="https://testserver") as client:
                admin1_tok = _login_tenant(client, username=ta.initial_admin_username, tenant_id=ta.tenant_id)
                admin1_emp_id, _, _ = asyncio.run(
                    _lookup_admin_ids(
                        p_url,
                        tenant_id=ta.tenant_id,
                        tenant_admin_account_id=ta.initial_admin_account_id,
                    )
                )
                admin2_acc = sample.accounts["王芳"]
                asyncio.run(
                    _promote_employee_to_tenant_admin(
                        p_url,
                        tenant_id=ta.tenant_id,
                        employee_id=admin2_acc.employee_ids_by_tenant["A"],
                        actor_account_id=ta.initial_admin_account_id,
                        actor_employee_id=admin1_emp_id,
                        now=base_now - timedelta(days=2),
                    )
                )

                dept_finance_id = ta.departments["finance"]
                dept_east_id = ta.departments["east"]
                scoped_acc = sample.accounts["张明"]
                scoped_emp_id = scoped_acc.employee_ids_by_tenant["A"]

                # 角色 1：部门级方案管理员（仅授予 finance 部门）
                r_role_mgr = client.post(
                    "/api/v1/tenant/roles",
                    headers=_auth(admin1_tok),
                    json={
                        "code": "finance_scheme_mgr",
                        "name": "财务部考核方案管理员",
                        "data_scope": {"type": "department_and_below"},
                        "permission_codes": [
                            ASSESSMENT_SCHEME_READ,
                            ASSESSMENT_SCHEME_MANAGE,
                            ASSESSMENT_FORMULA_EDIT,
                            ASSESSMENT_FORMULA_PUBLISH_REQUEST,
                            APPROVAL_REQUEST_READ,
                        ],
                    },
                )
                assert r_role_mgr.status_code == 201, r_role_mgr.text
                mgr_role_id = r_role_mgr.json()["role_id"]

                # 角色 2：华东区只含读/编辑/发起发布权限、不含 scheme:manage 的普通角色
                r_role_east = client.post(
                    "/api/v1/tenant/roles",
                    headers=_auth(admin1_tok),
                    json={
                        "code": "east_formula_member",
                        "name": "华东区公式成员",
                        "data_scope": {"type": "department_and_below"},
                        "permission_codes": [
                            ASSESSMENT_SCHEME_READ,
                            ASSESSMENT_FORMULA_EDIT,
                            ASSESSMENT_FORMULA_PUBLISH_REQUEST,
                            APPROVAL_REQUEST_READ,
                        ],
                    },
                )
                assert r_role_east.status_code == 201, r_role_east.text
                east_role_id = r_role_east.json()["role_id"]

                for dept_id, role_id in ((dept_finance_id, mgr_role_id), (dept_east_id, east_role_id)):
                    r_asgn = client.post(
                        "/api/v1/tenant/roles/assignments",
                        headers=_auth(admin1_tok),
                        json={"employee_id": str(scoped_emp_id), "role_id": role_id, "department_id": str(dept_id)},
                    )
                    assert r_asgn.status_code == 201, r_asgn.text

                # admin1 分别在 finance 与 east 创建方案
                r_fin = client.post(
                    "/api/v1/tenant/assessments/schemes",
                    headers=_auth(admin1_tok),
                    json={"code": "fin_monthly", "name": "财务部月度考核", "department_id": str(dept_finance_id)},
                )
                assert r_fin.status_code == 201, r_fin.text
                fin_scheme_id = UUID(r_fin.json()["id"])

                r_east_unshared = client.post(
                    "/api/v1/tenant/assessments/schemes",
                    headers=_auth(admin1_tok),
                    json={"code": "east_private", "name": "华东未共享方案", "department_id": str(dept_east_id)},
                )
                assert r_east_unshared.status_code == 201, r_east_unshared.text
                east_unshared_id = UUID(r_east_unshared.json()["id"])

                r_east_shared = client.post(
                    "/api/v1/tenant/assessments/schemes",
                    headers=_auth(admin1_tok),
                    json={"code": "east_shared", "name": "华东协作者共享方案", "department_id": str(dept_east_id)},
                )
                assert r_east_shared.status_code == 201, r_east_shared.text
                east_shared_id = UUID(r_east_shared.json()["id"])

                # 为华东未共享方案准备一个已确认并通过试算的版本，用于验证越权发起发布必被拦截
                base_formula = {
                    "formula_code": "east_private",
                    "version": 1,
                    "name": "华东未共享公式",
                    "effective_month": "2026-12",
                    "inputs": [
                        {"column_name": "employee_no", "label": "工号", "data_type": "string"},
                        {"column_name": "department_code", "label": "部门", "data_type": "string"},
                        {"column_name": "sales_actual", "label": "实际销售额", "data_type": "float"},
                        {"column_name": "sales_target", "label": "目标销售额", "data_type": "float"},
                    ],
                    "metrics": [
                        {
                            "code": "sales_rate",
                            "name": "销售达成率",
                            "weight": 1.0,
                            "input_columns": ["sales_actual", "sales_target"],
                            "steps": [
                                {
                                    "op": "achievement_rate",
                                    "actual_column": "sales_actual",
                                    "target_column": "sales_target",
                                },
                                {
                                    "op": "piecewise_score",
                                    "mode": "step",
                                    "bands": [{"min_value": 1.0, "max_value": None, "score": 100.0}],
                                    "default_score": 60.0,
                                },
                            ],
                            "source_excerpt": "实际销售额达到目标得100分，权重100%。",
                        }
                    ],
                }
                sample_rows = [
                    {"employee_no": "E001", "department_code": "EAST", "sales_actual": 120.0, "sales_target": 100.0}
                ]
                r_unshared_v = client.post(
                    f"/api/v1/tenant/assessments/schemes/{east_unshared_id}/versions",
                    headers=_auth(admin1_tok),
                    json={"effective_month": "2026-12", "formula_definition": base_formula},
                )
                assert r_unshared_v.status_code == 201, r_unshared_v.text
                unshared_vid = UUID(r_unshared_v.json()["id"])
                r_unshared_c = client.post(
                    f"/api/v1/tenant/assessments/schemes/{east_unshared_id}/versions/{unshared_vid}/confirm-metrics",
                    headers=_auth(admin1_tok),
                    json={"expected_row_version": 1, "metric_codes": ["sales_rate"]},
                )
                assert r_unshared_c.status_code == 200, r_unshared_c.text
                r_unshared_t = client.post(
                    f"/api/v1/tenant/assessments/schemes/{east_unshared_id}/versions/{unshared_vid}/trial-run",
                    headers=_auth(admin1_tok),
                    json={
                        "expected_row_version": r_unshared_c.json()["row_version"],
                        "sample_rows": sample_rows,
                        "expectations": [{"employee_no": "E001", "expected_total_score": 100.0}],
                    },
                )
                assert r_unshared_t.status_code == 200, r_unshared_t.text
                assert r_unshared_t.json()["status"] == "ready_for_approval"

                scoped_tok = _login_tenant(client, username=scoped_acc.username, tenant_id=ta.tenant_id)

                # (a) 未共享前：仅可见财务部方案，华东未共享方案在列表不可见，详情/编辑/建版本/发布均 404
                r_list0 = client.get("/api/v1/tenant/assessments/schemes", headers=_auth(scoped_tok))
                assert r_list0.status_code == 200, r_list0.text
                listed_ids0 = {item["id"]: item for item in r_list0.json()["items"]}
                assert str(fin_scheme_id) in listed_ids0
                assert listed_ids0[str(fin_scheme_id)]["can_edit"] is True
                assert str(east_unshared_id) not in listed_ids0
                assert str(east_shared_id) not in listed_ids0

                for method, path, body in (
                    ("GET", f"/api/v1/tenant/assessments/schemes/{east_unshared_id}", None),
                    (
                        "PATCH",
                        f"/api/v1/tenant/assessments/schemes/{east_unshared_id}",
                        {"expected_version": 1, "name": "越权修改华东方案"},
                    ),
                    (
                        "POST",
                        f"/api/v1/tenant/assessments/schemes/{east_unshared_id}/versions",
                        {"effective_month": "2026-12"},
                    ),
                    (
                        "POST",
                        f"/api/v1/tenant/assessments/schemes/{east_unshared_id}/versions/{unshared_vid}/request-publish",
                        {"expected_row_version": r_unshared_t.json()["row_version"], "reason": "越权发起华东发布"},
                    ),
                ):
                    r_blk = client.request(method, path, headers=_auth(scoped_tok), json=body)
                    assert r_blk.status_code == 404, f"{method} {path}: {r_blk.text}"

                # (b) 显式以 read 协作者共享 east_shared：
                # scoped 管理者可在列表与详情看到（can_edit=False），写操作返回 403
                r_grant_ro = client.put(
                    f"/api/v1/tenant/assessments/schemes/{east_shared_id}/collaborators",
                    headers=_auth(admin1_tok),
                    json={
                        "expected_collaborators_version": 1,
                        "grants": [
                            {
                                "grantee_type": "employee",
                                "grantee_id": str(scoped_emp_id),
                                "access_level": "read",
                            }
                        ],
                    },
                )
                assert r_grant_ro.status_code == 200, r_grant_ro.text

                r_list1 = client.get("/api/v1/tenant/assessments/schemes", headers=_auth(scoped_tok))
                assert r_list1.status_code == 200, r_list1.text
                listed_ids1 = {item["id"]: item for item in r_list1.json()["items"]}
                assert str(fin_scheme_id) in listed_ids1
                assert str(east_shared_id) in listed_ids1
                assert listed_ids1[str(east_shared_id)]["can_edit"] is False
                assert str(east_unshared_id) not in listed_ids1

                r_get_ro = client.get(
                    f"/api/v1/tenant/assessments/schemes/{east_shared_id}",
                    headers=_auth(scoped_tok),
                )
                assert r_get_ro.status_code == 200, r_get_ro.text
                assert r_get_ro.json()["can_edit"] is False

                r_ro_write = client.post(
                    f"/api/v1/tenant/assessments/schemes/{east_shared_id}/versions",
                    headers=_auth(scoped_tok),
                    json={"effective_month": "2026-12"},
                )
                assert r_ro_write.status_code == 403, r_ro_write.text
                assert r_ro_write.json()["code"] == ErrorCode.PERMISSION_DENIED

                # 升级为 edit 协作者：scoped 管理者可正常新建、确认、试算华东共享方案
                r_grant_ed = client.put(
                    f"/api/v1/tenant/assessments/schemes/{east_shared_id}/collaborators",
                    headers=_auth(admin1_tok),
                    json={
                        "expected_collaborators_version": 2,
                        "grants": [
                            {
                                "grantee_type": "employee",
                                "grantee_id": str(scoped_emp_id),
                                "access_level": "edit",
                            }
                        ],
                    },
                )
                assert r_grant_ed.status_code == 200, r_grant_ed.text

                r_list2 = client.get("/api/v1/tenant/assessments/schemes", headers=_auth(scoped_tok))
                listed_ids2 = {item["id"]: item for item in r_list2.json()["items"]}
                assert listed_ids2[str(east_shared_id)]["can_edit"] is True

                r_sh_v = client.post(
                    f"/api/v1/tenant/assessments/schemes/{east_shared_id}/versions",
                    headers=_auth(scoped_tok),
                    json={"effective_month": "2026-12", "formula_definition": base_formula},
                )
                assert r_sh_v.status_code == 201, r_sh_v.text
                shared_vid = UUID(r_sh_v.json()["id"])

                r_sh_c = client.post(
                    f"/api/v1/tenant/assessments/schemes/{east_shared_id}/versions/{shared_vid}/confirm-metrics",
                    headers=_auth(scoped_tok),
                    json={"expected_row_version": 1, "metric_codes": ["sales_rate"]},
                )
                assert r_sh_c.status_code == 200, r_sh_c.text

                r_sh_t = client.post(
                    f"/api/v1/tenant/assessments/schemes/{east_shared_id}/versions/{shared_vid}/trial-run",
                    headers=_auth(scoped_tok),
                    json={
                        "expected_row_version": r_sh_c.json()["row_version"],
                        "sample_rows": sample_rows,
                        "expectations": [{"employee_no": "E001", "expected_total_score": 100.0}],
                    },
                )
                assert r_sh_t.status_code == 200, r_sh_t.text
                assert r_sh_t.json()["status"] == "ready_for_approval"

                # (c) 在华东域对张明增加 assessment:formula:publish_request 显式拒绝规则：
                # 即使张明在财务部持有 publish_request 且为华东方案 edit 协作者，仍不可绕过同域拒绝规则！
                r_deny = client.post(
                    "/api/v1/tenant/grants/deny-rules",
                    headers=_auth(admin1_tok),
                    json={
                        "employee_id": str(scoped_emp_id),
                        "department_id": str(dept_east_id),
                        "rule_type": "permission",
                        "permission_code": ASSESSMENT_FORMULA_PUBLISH_REQUEST,
                    },
                )
                assert r_deny.status_code == 201, r_deny.text
                deny_rule_id = r_deny.json()["rule_id"]

                r_pub_denied_1 = client.post(
                    f"/api/v1/tenant/assessments/schemes/{east_shared_id}/versions/{shared_vid}/request-publish",
                    headers=_auth(scoped_tok),
                    json={"expected_row_version": r_sh_t.json()["row_version"], "reason": "尝试绕过华东拒绝规则"},
                )
                assert r_pub_denied_1.status_code == 403, r_pub_denied_1.text
                assert r_pub_denied_1.json()["code"] == ErrorCode.PERMISSION_DENIED

                r_pub_denied_2 = client.post(
                    "/api/v1/tenant/approvals",
                    headers=_auth(scoped_tok),
                    json={
                        "action": ApprovalAction.PUBLISH_ASSESSMENT_FORMULA.value,
                        "formula_version_id": str(shared_vid),
                        "reason": "经审批统一入口尝试绕过华东拒绝规则",
                    },
                )
                assert r_pub_denied_2.status_code == 403, r_pub_denied_2.text
                assert r_pub_denied_2.json()["code"] == ErrorCode.PERMISSION_DENIED

                # 删除该拒绝规则后，张明可正常发起华东共享方案发布审批
                r_del_deny = client.delete(
                    f"/api/v1/tenant/grants/deny-rules/{deny_rule_id}",
                    headers=_auth(admin1_tok),
                )
                assert r_del_deny.status_code == 204, r_del_deny.text

                r_pub_ok = client.post(
                    f"/api/v1/tenant/assessments/schemes/{east_shared_id}/versions/{shared_vid}/request-publish",
                    headers=_auth(scoped_tok),
                    json={"expected_row_version": r_sh_t.json()["row_version"], "reason": "拒绝规则移除后正常申请发布"},
                )
                assert r_pub_ok.status_code == 201, r_pub_ok.text
        finally:
            asyncio.run(cleanup_golden_sample(sample))


def test_assessment_source_file_validation_failure_preserves_staged_file_on_disk(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """回归测试（Blocker 2）：传入不支持扩展名（.pdf）或非法公式/数据源参数触发 422 时，
    严禁提前移动磁盘上的暂存文件，确保数据库中暂存状态、物理磁盘路径与后续下载/绑定完全一致。
    """
    from app.modules.files.storage import StorageNamespace, resolve_storage_path

    storage_root = tmp_path / "files"
    storage_root.mkdir()
    signing_key = secrets.token_hex(32)
    enc_key = generate_encryption_key()
    base_now = datetime(2026, 12, 12, 11, 0, 0, tzinfo=UTC)

    with temporary_platform_database(platform_admin_url) as (_db_name, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        try:
            ta = sample.tenants["A"]
            settings = _make_settings(p_url, signing_key, enc_key, storage_root)
            app = create_app(settings=settings)
            app.dependency_overrides[get_clock] = lambda: lambda: base_now

            with TestClient(app, base_url="https://testserver") as client:
                admin1_tok = _login_tenant(client, username=ta.initial_admin_username, tenant_id=ta.tenant_id)
                root_id = ta.departments["root"]

                r_scheme = client.post(
                    "/api/v1/tenant/assessments/schemes",
                    headers=_auth(admin1_tok),
                    json={"code": "disk_sync_scheme", "name": "磁盘一致性校验方案", "department_id": str(root_id)},
                )
                assert r_scheme.status_code == 201, r_scheme.text
                scheme_id = UUID(r_scheme.json()["id"])

                # 场景 1：上传不支持的 .pdf 暂存文件 -> 绑定到新建版本与触发提取均返回 422，且磁盘与库状态完好
                pdf_bytes = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"
                pdf_file_id = _upload_staged_file_via_multipart(
                    client,
                    token=admin1_tok,
                    filename="scheme_202612.pdf",
                    content=pdf_bytes,
                    declared_mime_type="application/pdf",
                )

                r_bad_pdf_ver = client.post(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/versions",
                    headers=_auth(admin1_tok),
                    json={"effective_month": "2026-12", "source_file_id": str(pdf_file_id)},
                )
                assert r_bad_pdf_ver.status_code == 422, r_bad_pdf_ver.text
                assert r_bad_pdf_ver.json()["code"] == ErrorCode.VALIDATION_FAILED

                # 校验 StoredFile 仍为 staged 且原磁盘路径完整可读、business_attachment 目录无残留
                async def _inspect_staged_file(fid: UUID) -> tuple[str, str, Path]:
                    p_eng = create_platform_engine(p_url)
                    p_fac = create_platform_session_factory(p_eng)
                    try:
                        async with (
                            p_fac() as p_s,
                            open_tenant_session(ta.tenant_id, platform_session=p_s, now=base_now) as t_s,
                        ):
                            row = (await t_s.execute(select(StoredFile).where(StoredFile.id == fid))).scalar_one()
                            phys = resolve_storage_path(
                                storage_root,
                                StorageNamespace.tenant(ta.tenant_id),
                                row.storage_key,
                                file_id=row.id,
                            )
                            return row.status, row.storage_key, phys
                    finally:
                        await p_eng.dispose()

                pdf_status, pdf_key, pdf_path = asyncio.run(_inspect_staged_file(pdf_file_id))
                assert pdf_status == FileStatus.STAGED.value
                assert "staged_upload" in pdf_key
                assert pdf_path.exists()
                assert pdf_path.read_bytes() == pdf_bytes
                # 确认文件列表中该暂存文件仍保持 staged 元数据
                r_files_list = client.get("/api/v1/tenant/files", headers=_auth(admin1_tok))
                assert r_files_list.status_code == 200, r_files_list.text
                files_by_id = {it["file_id"]: it for it in r_files_list.json()["items"]}
                assert files_by_id[str(pdf_file_id)]["status"] == FileStatus.STAGED.value

                # 场景 2：上传合法 .txt 暂存文件，分别搭配非法 formula_definition / 不存在 data_source_id 触发 422：
                # 暂存文件必须原封不动留在 staged_upload，且重试合法请求时可正常绑定！
                txt_bytes = "2026年12月考核方案：销售业绩权重60%，回款占比权重40%。".encode()
                txt_file_id = _upload_staged_file_via_multipart(
                    client,
                    token=admin1_tok,
                    filename="scheme_202612.txt",
                    content=txt_bytes,
                    declared_mime_type="text/plain",
                )

                # 2a) 非法 formula_definition（空 metrics）
                r_bad_formula = client.post(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/versions",
                    headers=_auth(admin1_tok),
                    json={
                        "effective_month": "2026-12",
                        "source_file_id": str(txt_file_id),
                        "formula_definition": {
                            "formula_code": "bad",
                            "version": 1,
                            "name": "非法空指标公式",
                            "effective_month": "2026-12",
                            "inputs": [],
                            "metrics": [],
                        },
                    },
                )
                assert r_bad_formula.status_code == 422, r_bad_formula.text

                # 2b) 不存在的数据源 ID（进入 service 层校验失败）
                r_bad_ds = client.post(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/versions",
                    headers=_auth(admin1_tok),
                    json={
                        "effective_month": "2026-12",
                        "source_file_id": str(txt_file_id),
                        "data_source_id": str(uuid4()),
                    },
                )
                assert r_bad_ds.status_code == 422, r_bad_ds.text

                txt_status, txt_key, txt_path = asyncio.run(_inspect_staged_file(txt_file_id))
                assert txt_status == FileStatus.STAGED.value
                assert "staged_upload" in txt_key
                assert txt_path.exists()
                assert txt_path.read_bytes() == txt_bytes

                # 使用同一个未受损的 txt_file_id 重试合法创建版本，必须成功绑定至 business_attachment
                r_ok_ver = client.post(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/versions",
                    headers=_auth(admin1_tok),
                    json={"effective_month": "2026-12", "source_file_id": str(txt_file_id)},
                )
                assert r_ok_ver.status_code == 201, r_ok_ver.text
                ok_vid = UUID(r_ok_ver.json()["id"])

                txt_bound_status, txt_bound_key, txt_bound_path = asyncio.run(_inspect_staged_file(txt_file_id))
                assert txt_bound_status == FileStatus.BOUND.value
                assert "business_attachment" in txt_bound_key
                assert txt_bound_path.exists()
                assert not txt_path.exists()

                # 场景 3：trigger_formula_extraction 替换绑定不支持的 .pdf -> 422 且原绑定文件与新 .pdf 暂存文件均完好
                r_bad_extract = client.post(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/versions/{ok_vid}/extract",
                    headers=_auth(admin1_tok),
                    json={"expected_row_version": 1, "source_file_id": str(pdf_file_id)},
                )
                assert r_bad_extract.status_code == 422, r_bad_extract.text
                pdf_status2, _, pdf_path2 = asyncio.run(_inspect_staged_file(pdf_file_id))
                assert pdf_status2 == FileStatus.STAGED.value
                assert pdf_path2.exists()
                txt_still_bound, _, txt_still_path = asyncio.run(_inspect_staged_file(txt_file_id))
                assert txt_still_bound == FileStatus.BOUND.value
                assert txt_still_path.exists()
        finally:
            asyncio.run(cleanup_golden_sample(sample))
