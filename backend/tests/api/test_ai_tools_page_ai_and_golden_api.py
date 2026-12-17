"""AI 工具与页面 AI 集成测试（C1/C2/C3）：黄金样表四出口零脱敏泄露、首写工具闭环与页面 AI 四接口。"""

from __future__ import annotations

import asyncio
import inspect
import json
import re
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from pydantic import SecretStr
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
)
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, DeltaToolCalls, FunctionModel
from sqlalchemy import select, update

from app.ai.providers import build_provider_key_aad
from app.auth.permissions import USER_EMPLOYEE_READ
from app.auth.tenant_audit import TenantAuditAction
from app.core.ai_deps import get_ai_inner_model_builder
from app.core.secret_box import SecretBox, generate_encryption_key
from app.core.security import hash_password
from app.core.settings import AppEnv, FileDeliveryMode, Settings
from app.db.ai_enums import AiProviderCode, AiScene
from app.db.platform.accounts import PlatformAccount, PlatformAdmin, PlatformAdminStatus
from app.db.platform.ai import AiModel, AiPlatformSceneRoute, AiProvider
from app.db.platform.plans import Plan
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.tenant.audit import TenantAuditEvent
from app.db.tenant.delegations import Delegation, DelegationDepartment, DelegationPermission
from app.db.tenant.rbac import PolicyVersion
from app.main import create_app
from app.tenancy import TenantEnginePool, open_tenant_session
from tests.ai_overrides import set_ai_override
from tests.conftest import require_test_pg_admin_url, temporary_platform_database
from tests.fixtures.permission_matrix_sample import (
    GOLDEN_ACCOUNT_PASSWORD,
    build_golden_sample,
    cleanup_golden_sample,
)

_MASKED_PHONE_RE = re.compile(r"1\d{2}\*{4}\d{4}")


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "X-Requested-With": "XMLHttpRequest"}


def _build_settings(db_url: str, storage_root: Path) -> Settings:
    return Settings(
        app_env=AppEnv.TEST,
        platform_database_url=SecretStr(db_url),
        token_signing_key=SecretStr(secrets.token_hex(32)),
        file_storage_root=storage_root,
        file_delivery_mode=FileDeliveryMode.DIRECT,
        config_encryption_key=SecretStr(generate_encryption_key()),
    )


def _login_tenant(client: TestClient, *, username: str, password: str, tenant_id: UUID) -> str:
    client.cookies.clear()
    r = client.post("/api/v1/session/login", json={"login": username, "password": password})
    assert r.status_code == 200, r.text
    pending = str(r.json()["access_token"])
    r_enter = client.post("/api/v1/session/tenant", headers=_auth(pending), json={"tenant_id": str(tenant_id)})
    assert r_enter.status_code == 200, r_enter.text
    return str(r_enter.json()["access_token"])


def _parse_sse_events(raw_text: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for line in raw_text.splitlines():
        if not line.startswith("data: "):
            continue
        payload = line[6:].strip()
        if not payload or payload == "[DONE]":
            continue
        parsed = json.loads(payload)
        if isinstance(parsed, dict):
            events.append(parsed)
    return events


def _ui_user_msg(text_val: str) -> dict[str, Any]:
    return {
        "id": f"msg_{uuid4().hex[:8]}",
        "role": "user",
        "parts": [{"type": "text", "text": text_val}],
    }


def _make_streaming_model(
    fn: Callable[[list[ModelMessage], AgentInfo], ModelResponse | Awaitable[ModelResponse]],
) -> FunctionModel:
    async def _stream(messages: list[ModelMessage], info: AgentInfo) -> AsyncIterator[str | DeltaToolCalls]:
        resp = fn(messages, info)
        if inspect.isawaitable(resp):
            resp = await resp
        assert isinstance(resp, ModelResponse)
        tool_idx = 0
        for part in resp.parts:
            if isinstance(part, TextPart):
                yield part.content
            elif isinstance(part, ToolCallPart):
                args_str = part.args if isinstance(part.args, str) else json.dumps(part.args or {}, ensure_ascii=False)
                yield {
                    tool_idx: DeltaToolCall(
                        name=part.tool_name,
                        json_args=args_str,
                        tool_call_id=part.tool_call_id,
                    )
                }
                tool_idx += 1

    return FunctionModel(function=fn, stream_function=_stream)


def _dump_messages_text(messages: list[ModelMessage]) -> str:
    chunks: list[str] = []
    for msg in messages:
        for part in msg.parts:
            content = getattr(part, "content", None)
            if isinstance(content, str):
                chunks.append(content)
            elif content is not None:
                chunks.append(json.dumps(content, ensure_ascii=False, default=str))
    return "\n".join(chunks)


async def _seed_all_ai_routes(db_url: str, *, enc_key: str) -> None:
    box = SecretBox(enc_key)
    engine = create_platform_engine(db_url)
    factory = create_platform_session_factory(engine)
    try:
        async with factory() as s, s.begin():
            adm = PlatformAccount(
                id=uuid4(),
                username=f"s6_p3_{uuid4().hex[:6]}",
                display_name="平台管理员",
                email=f"p3_{uuid4().hex[:6]}@example.com",
                password_hash=hash_password(GOLDEN_ACCOUNT_PASSWORD),
                password_change_required=False,
            )
            s.add(adm)
            await s.flush()
            s.add(PlatformAdmin(account_id=adm.id, status=PlatformAdminStatus.ENABLED))
            s.add(
                AiProvider(
                    provider_code=AiProviderCode.DEEPSEEK,
                    enabled=True,
                    api_key_ciphertext=box.encrypt(
                        "sk-test-platform-key-1234",
                        aad=build_provider_key_aad(AiProviderCode.DEEPSEEK, tenant_id=None),
                    ),
                    key_last4="1234",
                    version=1,
                    updated_by_account_id=adm.id,
                )
            )
            model = AiModel(
                provider_code=AiProviderCode.DEEPSEEK,
                model_name="deepseek-chat",
                display_name="DeepSeek Chat",
                input_price_per_million=Decimal("2.0"),
                output_price_per_million=Decimal("8.0"),
                enabled=True,
                version=1,
                updated_by_account_id=adm.id,
            )
            s.add(model)
            await s.flush()
            for scene in AiScene:
                s.add(
                    AiPlatformSceneRoute(
                        scene=scene,
                        primary_model_id=model.id,
                        backup_model_id=None,
                        prompt_version="v1",
                        version=1,
                        updated_by_account_id=adm.id,
                    )
                )
            await s.execute(update(Plan).values(ai_requests_per_user_per_minute=200))
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# C1: 黄金样表四出口一致性（列表 / 详情 / 导出 / AI 网关外发载荷）
# ---------------------------------------------------------------------------


def test_c1_golden_sample_four_exits_and_ai_egress_zero_pii(tmp_path: Path) -> None:
    """对张明 / 李华 / 赵磊（有效、到期、王芳停用）/ 陈静（租户 B）断言四出口一致且 AI 外发零明文手机号/零脱敏掩码。"""
    storage_root = (tmp_path / "storage").resolve()
    storage_root.mkdir(parents=True, exist_ok=True)

    with temporary_platform_database(require_test_pg_admin_url()) as (_db_name, db_url):
        sample = asyncio.run(build_golden_sample(db_url))
        try:
            settings = _build_settings(db_url, storage_root)
            asyncio.run(_seed_all_ai_routes(db_url, enc_key=settings.config_encryption_key.get_secret_value()))

            tenant_a = sample.tenants["A"]
            tenant_b = sample.tenants["B"]
            r1_id = str(tenant_a.records["R1"])
            r2_id = str(tenant_a.records["R2"])
            r3_id = str(tenant_a.records["R3"])
            r4_id = str(tenant_b.records["R4"])

            # 给赵磊建立来自王芳（dept_manager）的临时委托，使其在有效期内对研发部 R1 可见
            async def _create_zhao_delegation() -> UUID:
                eng = create_platform_engine(db_url)
                fac = create_platform_session_factory(eng)
                pool = TenantEnginePool()
                try:
                    async with (
                        fac() as ps,
                        open_tenant_session(tenant_a.tenant_id, platform_session=ps, engine_pool=pool) as ts,
                        ts.begin(),
                    ):
                        now_u = datetime.now(UTC)
                        d = Delegation(
                            delegator_employee_id=sample.accounts["王芳"].employee_ids_by_tenant["A"],
                            delegatee_employee_id=sample.accounts["赵磊"].employee_ids_by_tenant["A"],
                            starts_at=now_u - timedelta(hours=1),
                            ends_at=now_u + timedelta(hours=24),
                            reason="黄金样表委托测试",
                        )
                        ts.add(d)
                        await ts.flush()
                        ts.add(DelegationPermission(delegation_id=d.id, permission_code=USER_EMPLOYEE_READ))
                        ts.add(DelegationDepartment(delegation_id=d.id, department_id=tenant_a.departments["sales_1"]))
                        await ts.execute(update(PolicyVersion).values(version=PolicyVersion.version + 1))
                        return d.id
                finally:
                    await pool.dispose_all()
                    await eng.dispose()

            delegation_id = asyncio.run(_create_zhao_delegation())

            # 模型先发起 employee_search + employee_get，再在收到 ToolReturnPart 后捕获外发全文并返回文本
            captured_egress_by_tag: dict[str, str] = {}
            probe_target_ids: dict[str, list[str]] = {"ids": []}
            current_tag: dict[str, str] = {"tag": ""}

            def _c1_model(messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
                if messages and isinstance(messages[-1], ModelRequest):
                    has_return = any(getattr(p, "part_kind", "") == "tool-return" for p in messages[-1].parts)
                    if has_return:
                        captured_egress_by_tag[current_tag["tag"]] = _dump_messages_text(messages)
                        return ModelResponse(parts=[TextPart(content="已完成脱敏汇总。")])
                calls: list[ToolCallPart] = [
                    ToolCallPart(
                        tool_name="employee_search", args={"page_size": 20}, tool_call_id=f"s_{uuid4().hex[:6]}"
                    )
                ]
                for idx, emp_id in enumerate(probe_target_ids["ids"]):
                    calls.append(
                        ToolCallPart(
                            tool_name="employee_get",
                            args={"employee_id": emp_id},
                            tool_call_id=f"g_{idx}_{uuid4().hex[:6]}",
                        )
                    )
                return ModelResponse(parts=calls)

            app = create_app(settings=settings)
            set_ai_override(
                app, get_ai_inner_model_builder, lambda _target, _timeout: (_make_streaming_model(_c1_model), None)
            )

            with TestClient(app) as client:

                def _run_ai_probe(token: str, *, tag: str, target_ids: list[str]) -> str:
                    current_tag["tag"] = tag
                    probe_target_ids["ids"] = target_ids
                    conv_id = client.post("/api/v1/tenant/ai/conversations", headers=_auth(token)).json()[
                        "conversation_id"
                    ]
                    r = client.post(
                        f"/api/v1/tenant/ai/conversations/{conv_id}/chat",
                        headers=_auth(token),
                        json={"messages": [_ui_user_msg(f"查询员工信息_{tag}")]},
                    )
                    assert r.status_code == 200, r.text
                    return captured_egress_by_tag[tag]

                # 1) 张明（Tenant A）：R1 明文手机权、R2 脱敏手机权、R3 无权
                zm_tok = _login_tenant(
                    client,
                    username=sample.accounts["张明"].username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                # 列表与详情出口
                zm_list = {
                    item["employee_no"]: item
                    for item in client.get("/api/v1/tenant/users/employees?page_size=50", headers=_auth(zm_tok)).json()[
                        "items"
                    ]
                }
                assert zm_list["R1"]["phone"] == "13800138001"
                assert zm_list["R2"]["phone"] == "138****8002"
                assert "R3" not in zm_list
                assert (
                    client.get(f"/api/v1/tenant/users/employees/{r1_id}", headers=_auth(zm_tok)).json()["phone"]
                    == "13800138001"
                )
                assert (
                    client.get(f"/api/v1/tenant/users/employees/{r2_id}", headers=_auth(zm_tok)).json()["phone"]
                    == "138****8002"
                )
                assert client.get(f"/api/v1/tenant/users/employees/{r3_id}", headers=_auth(zm_tok)).status_code == 404
                # 导出出口（同步或异步创建成功）
                zm_exp = client.post(
                    "/api/v1/tenant/users/exports", headers=_auth(zm_tok), json={"scope": "all_filtered"}
                )
                assert zm_exp.status_code in (200, 201, 202), zm_exp.text
                # AI 出口（经 GatewayModel 外发过滤）
                zm_ai_payload = _run_ai_probe(zm_tok, tag="zm", target_ids=[r1_id, r2_id, r3_id])
                assert "R1" in zm_ai_payload
                assert "R2" in zm_ai_payload
                assert "R3" not in zm_ai_payload
                assert "无权限或不存在" in zm_ai_payload
                assert "13800138001" not in zm_ai_payload
                assert "13800138002" not in zm_ai_payload
                assert _MASKED_PHONE_RE.search(zm_ai_payload) is None

                # 2) 李华（Tenant A）：R1 可见（导出被显式拒绝），AI 外发不含手机号或掩码
                lh_tok = _login_tenant(
                    client,
                    username=sample.accounts["李华"].username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                lh_list = {
                    item["employee_no"]: item
                    for item in client.get("/api/v1/tenant/users/employees?page_size=50", headers=_auth(lh_tok)).json()[
                        "items"
                    ]
                }
                assert "R1" in lh_list
                assert "R2" not in lh_list
                assert client.get(f"/api/v1/tenant/users/employees/{r1_id}", headers=_auth(lh_tok)).status_code == 200
                assert (
                    client.post(
                        "/api/v1/tenant/users/exports", headers=_auth(lh_tok), json={"scope": "all_filtered"}
                    ).status_code
                    == 403
                )
                lh_ai_payload = _run_ai_probe(lh_tok, tag="lh", target_ids=[r1_id, r2_id])
                assert "R1" in lh_ai_payload
                assert "R2" not in lh_ai_payload
                assert "13800138001" not in lh_ai_payload
                assert _MASKED_PHONE_RE.search(lh_ai_payload) is None

                # 3) 赵磊（Tenant A）：委托有效见 R1 且零手机/掩码；到期与王芳停用后 R1 整条消失
                zl_tok = _login_tenant(
                    client,
                    username=sample.accounts["赵磊"].username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                assert client.get(f"/api/v1/tenant/users/employees/{r1_id}", headers=_auth(zl_tok)).status_code == 200
                zl_active_payload = _run_ai_probe(zl_tok, tag="zl_active", target_ids=[r1_id])
                assert "R1" in zl_active_payload
                assert "13800138001" not in zl_active_payload
                assert _MASKED_PHONE_RE.search(zl_active_payload) is None

                # 使委托过期 -> 实时重算权限后，列表/详情/AI 出口 R1 整条消失
                async def _set_delegation_window(starts_at: datetime, ends_at: datetime) -> None:
                    eng = create_platform_engine(db_url)
                    fac = create_platform_session_factory(eng)
                    pool = TenantEnginePool()
                    try:
                        async with (
                            fac() as ps,
                            open_tenant_session(tenant_a.tenant_id, platform_session=ps, engine_pool=pool) as ts,
                            ts.begin(),
                        ):
                            await ts.execute(
                                update(Delegation)
                                .where(Delegation.id == delegation_id)
                                .values(starts_at=starts_at, ends_at=ends_at)
                            )
                            new_pv = (
                                await ts.execute(
                                    update(PolicyVersion)
                                    .values(version=PolicyVersion.version + 1)
                                    .returning(PolicyVersion.version)
                                )
                            ).scalar_one()
                        if ps.in_transaction():
                            await ps.rollback()
                        async with ps.begin():
                            from sqlalchemy import text as sa_text

                            await ps.execute(
                                sa_text("SELECT pg_notify('auth_policy_changed', :payload)"),
                                {
                                    "payload": json.dumps(
                                        {"tenant_id": str(tenant_a.tenant_id), "policy_version": int(new_pv)}
                                    )
                                },
                            )
                    finally:
                        await pool.dispose_all()
                        await eng.dispose()

                asyncio.run(
                    _set_delegation_window(
                        datetime.now(UTC) - timedelta(hours=2),
                        datetime.now(UTC) - timedelta(minutes=5),
                    )
                )
                assert client.get(f"/api/v1/tenant/users/employees/{r1_id}", headers=_auth(zl_tok)).status_code == 404
                zl_expired_payload = _run_ai_probe(zl_tok, tag="zl_expired", target_ids=[r1_id])
                assert "R1" not in zl_expired_payload
                assert "记录一" not in zl_expired_payload
                assert "无权限或不存在" in zl_expired_payload

                # 恢复委托有效期，但经正式接口停用委托人王芳 -> 列表/详情/AI 出口 R1 再次整条消失
                asyncio.run(
                    _set_delegation_window(
                        datetime.now(UTC) - timedelta(hours=1),
                        datetime.now(UTC) + timedelta(hours=24),
                    )
                )
                adm_a_tok = _login_tenant(
                    client,
                    username=tenant_a.initial_admin_username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                wf_emp_id = str(sample.accounts["王芳"].employee_ids_by_tenant["A"])
                r_dis_wf = client.post(
                    f"/api/v1/tenant/users/employees/{wf_emp_id}/disable",
                    headers=_auth(adm_a_tok),
                )
                assert r_dis_wf.status_code == 200, r_dis_wf.text
                assert client.get(f"/api/v1/tenant/users/employees/{r1_id}", headers=_auth(zl_tok)).status_code == 404
                zl_disabled_payload = _run_ai_probe(zl_tok, tag="zl_wf_disabled", target_ids=[r1_id])
                assert "R1" not in zl_disabled_payload
                assert "记录一" not in zl_disabled_payload

                # 4) 陈静（Tenant B）：可见 R4（零手机/零掩码），且绝查不到租户 A 的 R1
                cj_tok = _login_tenant(
                    client,
                    username=sample.accounts["陈静"].username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_b.tenant_id,
                )
                assert client.get(f"/api/v1/tenant/users/employees/{r4_id}", headers=_auth(cj_tok)).status_code == 200
                assert client.get(f"/api/v1/tenant/users/employees/{r1_id}", headers=_auth(cj_tok)).status_code == 404
                cj_ai_payload = _run_ai_probe(cj_tok, tag="cj_b", target_ids=[r4_id, r1_id])
                assert "R4" in cj_ai_payload
                assert "R1" not in cj_ai_payload
                assert "13800138001" not in cj_ai_payload
                assert "13900139004" not in cj_ai_payload
                assert _MASKED_PHONE_RE.search(cj_ai_payload) is None
        finally:
            asyncio.run(cleanup_golden_sample(sample))


# ---------------------------------------------------------------------------
# C2: 首写工具 announcement_update_draft 全闭环、via_ai 审计、冲突/非法输入/无编辑权作废、双草稿批量
# ---------------------------------------------------------------------------


def test_c2_announcement_update_draft_adr0008_and_edge_cases(tmp_path: Path) -> None:
    storage_root = (tmp_path / "storage").resolve()
    storage_root.mkdir(parents=True, exist_ok=True)

    with temporary_platform_database(require_test_pg_admin_url()) as (_db_name, db_url):
        sample = asyncio.run(build_golden_sample(db_url))
        try:
            settings = _build_settings(db_url, storage_root)
            asyncio.run(_seed_all_ai_routes(db_url, enc_key=settings.config_encryption_key.get_secret_value()))
            tenant_a = sample.tenants["A"]

            scripted_calls: dict[str, list[ToolCallPart]] = {"calls": []}

            def _c2_model(messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
                if (
                    messages
                    and isinstance(messages[-1], ModelRequest)
                    and any(getattr(p, "part_kind", "") == "tool-return" for p in messages[-1].parts)
                ):
                    return ModelResponse(parts=[TextPart(content="公告草稿处理已完成。")])
                return ModelResponse(parts=list(scripted_calls["calls"]))

            app = create_app(settings=settings)
            set_ai_override(
                app, get_ai_inner_model_builder, lambda _target, _timeout: (_make_streaming_model(_c2_model), None)
            )

            with TestClient(app) as client:
                adm_tok = _login_tenant(
                    client,
                    username=tenant_a.initial_admin_username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )

                def _create_draft(title: str) -> tuple[str, int]:
                    r = client.post(
                        "/api/v1/tenant/announcements",
                        headers=_auth(adm_tok),
                        json={
                            "title": title,
                            "summary": "原始摘要",
                            "level": "normal",
                            "enforced": False,
                            "min_read_seconds": 0,
                            "content": {
                                "type": "doc",
                                "content": [{"type": "paragraph", "content": [{"type": "text", "text": "旧正文"}]}],
                            },
                            "targets": {"all": True},
                        },
                    )
                    assert r.status_code == 200, r.text
                    return str(r.json()["id"]), int(r.json()["version"])

                # 1) 完整 ADR 0008 闭环（含 h4 降 h3 + HTML 去标签 + via_ai=true & confirmation_id 业务审计）
                d1_id, d1_ver = _create_draft("周会通知草稿")
                scripted_calls["calls"] = [
                    ToolCallPart(
                        tool_name="announcement_update_draft",
                        args={
                            "announcement_id": d1_id,
                            "expected_version": d1_ver,
                            "title": "周会通知（AI 润色版）",
                            "summary": "更新后的摘要",
                            "content_markdown": "#### 四级标题\n\n请查阅 <b>重要说明</b> 与会议议程。",
                        },
                        tool_call_id="tc_ann_1",
                    )
                ]
                conv1 = client.post("/api/v1/tenant/ai/conversations", headers=_auth(adm_tok)).json()["conversation_id"]
                r_p1 = client.post(
                    f"/api/v1/tenant/ai/conversations/{conv1}/chat",
                    headers=_auth(adm_tok),
                    json={"messages": [_ui_user_msg("帮我润色周会通知草稿")]},
                )
                assert r_p1.status_code == 200, r_p1.text
                cards1 = [e["data"] for e in _parse_sse_events(r_p1.text) if e.get("type") == "data-ai-confirmation"]
                assert len(cards1) == 1
                assert cards1[0]["state"] == "open"
                conf1_id = cards1[0]["confirmation_id"]

                assert (
                    client.post(
                        f"/api/v1/tenant/ai/confirmations/{conf1_id}/decision",
                        headers=_auth(adm_tok),
                        json={"decision": "approve"},
                    ).json()["batch_complete"]
                    is True
                )
                r_res1 = client.post(
                    f"/api/v1/tenant/ai/conversations/{conv1}/chat",
                    headers=_auth(adm_tok),
                    json={"messages": [], "trigger": "resume-approval"},
                )
                assert r_res1.status_code == 200, r_res1.text

                # 校验公告草稿已更新、version+1、h4 降 h3、HTML 去标签
                d1_after = client.get(f"/api/v1/tenant/announcements/{d1_id}", headers=_auth(adm_tok)).json()
                assert d1_after["version"] == d1_ver + 1
                assert d1_after["title"] == "周会通知（AI 润色版）"
                nodes = d1_after["content"]["content"]
                assert nodes[0]["type"] == "heading"
                assert nodes[0]["attrs"]["level"] == 3
                assert "<b>" not in json.dumps(d1_after["content"], ensure_ascii=False)
                assert "重要说明" in json.dumps(d1_after["content"], ensure_ascii=False)

                # 校验业务审计 announcement.draft_saved 携带 via_ai=True 与 confirmation_id
                async def _assert_via_ai_audit() -> None:
                    eng = create_platform_engine(db_url)
                    fac = create_platform_session_factory(eng)
                    pool = TenantEnginePool()
                    try:
                        async with (
                            fac() as ps,
                            open_tenant_session(tenant_a.tenant_id, platform_session=ps, engine_pool=pool) as ts,
                        ):
                            audits = list(
                                (
                                    await ts.execute(
                                        select(TenantAuditEvent).where(
                                            TenantAuditEvent.action == TenantAuditAction.ANNOUNCEMENT_DRAFT_SAVED.value,
                                            TenantAuditEvent.target_id == d1_id,
                                        )
                                    )
                                )
                                .scalars()
                                .all()
                            )
                            assert any(
                                a.detail.get("via_ai") is True and a.detail.get("confirmation_id") == conf1_id
                                for a in audits
                            )
                    finally:
                        await pool.dispose_all()
                        await eng.dispose()

                asyncio.run(_assert_via_ai_audit())

                # 2) 暂停前版本不匹配 -> 卡片直接作废 void(version_conflict)
                scripted_calls["calls"] = [
                    ToolCallPart(
                        tool_name="announcement_update_draft",
                        args={
                            "announcement_id": d1_id,
                            "expected_version": 1,  # 当前已是 2
                            "title": "过期版本修改",
                            "content_markdown": "测试内容",
                        },
                        tool_call_id="tc_ann_stale",
                    )
                ]
                conv2 = client.post("/api/v1/tenant/ai/conversations", headers=_auth(adm_tok)).json()["conversation_id"]
                r_stale = client.post(
                    f"/api/v1/tenant/ai/conversations/{conv2}/chat",
                    headers=_auth(adm_tok),
                    json={"messages": [_ui_user_msg("用旧版本改草稿")]},
                )
                c_stale = next(
                    e["data"] for e in _parse_sse_events(r_stale.text) if e.get("type") == "data-ai-confirmation"
                )
                assert c_stale["state"] == "void"
                assert c_stale["void_reason"] == "version_conflict"

                # 3) 暂停后恢复前被他人并发修改 -> 恢复时返回 version_conflict 且绝不覆盖他人版本
                scripted_calls["calls"] = [
                    ToolCallPart(
                        tool_name="announcement_update_draft",
                        args={
                            "announcement_id": d1_id,
                            "expected_version": 2,
                            "title": "不应覆盖的新标题",
                            "content_markdown": "不应覆盖的正文",
                        },
                        tool_call_id="tc_ann_race",
                    )
                ]
                conv3 = client.post("/api/v1/tenant/ai/conversations", headers=_auth(adm_tok)).json()["conversation_id"]
                r_race = client.post(
                    f"/api/v1/tenant/ai/conversations/{conv3}/chat",
                    headers=_auth(adm_tok),
                    json={"messages": [_ui_user_msg("准备修改草稿")]},
                )
                c_race = next(
                    e["data"] for e in _parse_sse_events(r_race.text) if e.get("type") == "data-ai-confirmation"
                )
                assert c_race["state"] == "open"

                # 人工并发保存把草稿推进到 version=3
                r_human = client.patch(
                    f"/api/v1/tenant/announcements/{d1_id}/draft",
                    headers=_auth(adm_tok),
                    json={"expected_version": 2, "title": "人工优先保存版"},
                )
                assert r_human.status_code == 200
                assert r_human.json()["version"] == 3

                assert (
                    client.post(
                        f"/api/v1/tenant/ai/confirmations/{c_race['confirmation_id']}/decision",
                        headers=_auth(adm_tok),
                        json={"decision": "approve"},
                    ).status_code
                    == 200
                )
                r_race_res = client.post(
                    f"/api/v1/tenant/ai/conversations/{conv3}/chat",
                    headers=_auth(adm_tok),
                    json={"messages": [], "trigger": "resume-approval"},
                )
                assert r_race_res.status_code == 200
                race_cards = [
                    e["data"] for e in _parse_sse_events(r_race_res.text) if e.get("type") == "data-ai-confirmation"
                ]
                assert any(c.get("void_reason") == "version_conflict" for c in race_cards)
                # 草稿标题保持人工优先保存版、版本仍为 3
                d1_check = client.get(f"/api/v1/tenant/announcements/{d1_id}", headers=_auth(adm_tok)).json()
                assert d1_check["version"] == 3
                assert d1_check["title"] == "人工优先保存版"

                # 4) Markdown 含图片 -> 作废 markdown_invalid；已发布非草稿 -> 作废 state_invalid
                scripted_calls["calls"] = [
                    ToolCallPart(
                        tool_name="announcement_update_draft",
                        args={
                            "announcement_id": d1_id,
                            "expected_version": 3,
                            "title": "带图标题",
                            "content_markdown": "说明 ![外链图](https://example.com/a.png)",
                        },
                        tool_call_id="tc_ann_img",
                    )
                ]
                conv4 = client.post("/api/v1/tenant/ai/conversations", headers=_auth(adm_tok)).json()["conversation_id"]
                r_img = client.post(
                    f"/api/v1/tenant/ai/conversations/{conv4}/chat",
                    headers=_auth(adm_tok),
                    json={"messages": [_ui_user_msg("插入图片")]},
                )
                c_img = next(
                    e["data"] for e in _parse_sse_events(r_img.text) if e.get("type") == "data-ai-confirmation"
                )
                assert c_img["state"] == "void"
                assert c_img["void_reason"] == "state_invalid"

                # 发布 d1 后再尝试用 AI 改 -> void(state_invalid)
                r_pub = client.post(
                    f"/api/v1/tenant/announcements/{d1_id}/publish",
                    headers=_auth(adm_tok),
                    json={"expected_version": 3},
                )
                assert r_pub.status_code == 200
                d1_pub_ver = int(
                    client.get(f"/api/v1/tenant/announcements/{d1_id}", headers=_auth(adm_tok)).json()["version"]
                )
                scripted_calls["calls"] = [
                    ToolCallPart(
                        tool_name="announcement_update_draft",
                        args={
                            "announcement_id": d1_id,
                            "expected_version": d1_pub_ver,
                            "title": "修改已发布公告",
                            "content_markdown": "正文",
                        },
                        tool_call_id="tc_ann_pub",
                    )
                ]
                conv5 = client.post("/api/v1/tenant/ai/conversations", headers=_auth(adm_tok)).json()["conversation_id"]
                r_pub_try = client.post(
                    f"/api/v1/tenant/ai/conversations/{conv5}/chat",
                    headers=_auth(adm_tok),
                    json={"messages": [_ui_user_msg("改已发布公告")]},
                )
                c_pub = next(
                    e["data"] for e in _parse_sse_events(r_pub_try.text) if e.get("type") == "data-ai-confirmation"
                )
                assert c_pub["state"] == "void"
                assert c_pub["void_reason"] == "state_invalid"

                # 5) 一次提议两份草稿：批准 A、拒绝 B -> 仅 A 更新，B 原封不动
                da_id, da_ver = _create_draft("草稿A原名")
                db_id, db_ver = _create_draft("草稿B原名")
                scripted_calls["calls"] = [
                    ToolCallPart(
                        tool_name="announcement_update_draft",
                        args={
                            "announcement_id": da_id,
                            "expected_version": da_ver,
                            "title": "草稿A已更新",
                            "content_markdown": "草稿A新正文",
                        },
                        tool_call_id="tc_dual_a",
                    ),
                    ToolCallPart(
                        tool_name="announcement_update_draft",
                        args={
                            "announcement_id": db_id,
                            "expected_version": db_ver,
                            "title": "草稿B不应更新",
                            "content_markdown": "草稿B新正文",
                        },
                        tool_call_id="tc_dual_b",
                    ),
                ]
                conv6 = client.post("/api/v1/tenant/ai/conversations", headers=_auth(adm_tok)).json()["conversation_id"]
                r_dual = client.post(
                    f"/api/v1/tenant/ai/conversations/{conv6}/chat",
                    headers=_auth(adm_tok),
                    json={"messages": [_ui_user_msg("批量修改两份草稿")]},
                )
                dual_cards = [
                    e["data"] for e in _parse_sse_events(r_dual.text) if e.get("type") == "data-ai-confirmation"
                ]
                assert len(dual_cards) == 2
                card_a = next(c for c in dual_cards if c["tool_call_id"] == "tc_dual_a")
                card_b = next(c for c in dual_cards if c["tool_call_id"] == "tc_dual_b")

                assert (
                    client.post(
                        f"/api/v1/tenant/ai/confirmations/{card_a['confirmation_id']}/decision",
                        headers=_auth(adm_tok),
                        json={"decision": "approve"},
                    ).json()["batch_complete"]
                    is False
                )
                assert (
                    client.post(
                        f"/api/v1/tenant/ai/confirmations/{card_b['confirmation_id']}/decision",
                        headers=_auth(adm_tok),
                        json={"decision": "reject"},
                    ).json()["batch_complete"]
                    is True
                )
                assert (
                    client.post(
                        f"/api/v1/tenant/ai/conversations/{conv6}/chat",
                        headers=_auth(adm_tok),
                        json={"messages": [], "trigger": "resume-approval"},
                    ).status_code
                    == 200
                )

                da_after = client.get(f"/api/v1/tenant/announcements/{da_id}", headers=_auth(adm_tok)).json()
                db_after = client.get(f"/api/v1/tenant/announcements/{db_id}", headers=_auth(adm_tok)).json()
                assert da_after["title"] == "草稿A已更新"
                assert da_after["version"] == da_ver + 1
                assert db_after["title"] == "草稿B原名"
                assert db_after["version"] == db_ver

                # 6) 持有 announcement:draft:edit 但既非作者/协作者也无 manage 权限 -> 预检作废 permission_denied
                r_role = client.post(
                    "/api/v1/tenant/roles",
                    headers=_auth(adm_tok),
                    json={
                        "code": "draft_editor_only",
                        "name": "仅草稿编辑角色",
                        "description": "不含 announcement:item:manage",
                        "permission_codes": ["announcement:item:read", "announcement:draft:edit", "ai:assistant:use"],
                        "data_scope": {"type": "all"},
                        "field_policies": [],
                    },
                )
                assert r_role.status_code in (200, 201), r_role.text
                draft_role_id = r_role.json()["role_id"]
                lh_emp_id = str(sample.accounts["李华"].employee_ids_by_tenant["A"])
                r_assign = client.post(
                    "/api/v1/tenant/roles/assignments",
                    headers=_auth(adm_tok),
                    json={
                        "employee_id": lh_emp_id,
                        "role_id": draft_role_id,
                        "department_id": str(tenant_a.departments["root"]),
                    },
                )
                assert r_assign.status_code in (200, 201), r_assign.text

                lh_tok = _login_tenant(
                    client,
                    username=sample.accounts["李华"].username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                scripted_calls["calls"] = [
                    ToolCallPart(
                        tool_name="announcement_update_draft",
                        args={
                            "announcement_id": db_id,
                            "expected_version": db_ver,
                            "title": "非协作者越权修改",
                            "content_markdown": "越权内容",
                        },
                        tool_call_id="tc_ann_no_obj_perm",
                    )
                ]
                conv7 = client.post("/api/v1/tenant/ai/conversations", headers=_auth(lh_tok)).json()["conversation_id"]
                r_no_obj = client.post(
                    f"/api/v1/tenant/ai/conversations/{conv7}/chat",
                    headers=_auth(lh_tok),
                    json={"messages": [_ui_user_msg("修改他人草稿")]},
                )
                assert r_no_obj.status_code == 200, r_no_obj.text
                c_no_obj = next(
                    e["data"] for e in _parse_sse_events(r_no_obj.text) if e.get("type") == "data-ai-confirmation"
                )
                assert c_no_obj["state"] == "void"
                assert c_no_obj["void_reason"] in {"permission_denied", "not_found"}
        finally:
            asyncio.run(cleanup_golden_sample(sample))


# ---------------------------------------------------------------------------
# C3: 页面 AI 四接口（list-filter / record-summary / form-fill / writing-assist）+ 权限拦截
# ---------------------------------------------------------------------------


def test_c3_page_ai_four_endpoints_and_permissions(tmp_path: Path) -> None:
    storage_root = (tmp_path / "storage").resolve()
    storage_root.mkdir(parents=True, exist_ok=True)

    with temporary_platform_database(require_test_pg_admin_url()) as (_db_name, db_url):
        sample = asyncio.run(build_golden_sample(db_url))
        try:
            settings = _build_settings(db_url, storage_root)
            asyncio.run(_seed_all_ai_routes(db_url, enc_key=settings.config_encryption_key.get_secret_value()))
            tenant_a = sample.tenants["A"]
            dev_dept_id = str(tenant_a.departments["sales_1"])
            fin_dept_id = str(tenant_a.departments["finance"])
            r1_id = str(tenant_a.records["R1"])

            captured_page_payloads: list[str] = []
            next_structured_output: dict[str, Any] = {"args": {}}

            def _page_model(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
                captured_page_payloads.append(_dump_messages_text(messages))
                out_tool_name = info.output_tools[0].name if info.output_tools else "final_result"
                return ModelResponse(
                    parts=[
                        ToolCallPart(
                            tool_name=out_tool_name,
                            args=next_structured_output["args"],
                            tool_call_id=f"out_{uuid4().hex[:6]}",
                        )
                    ]
                )

            app = create_app(settings=settings)
            set_ai_override(
                app, get_ai_inner_model_builder, lambda _target, _timeout: (_make_streaming_model(_page_model), None)
            )

            with TestClient(app) as client:
                adm_tok = _login_tenant(
                    client,
                    username=tenant_a.initial_admin_username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                zm_tok = _login_tenant(
                    client,
                    username=sample.accounts["张明"].username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                lh_tok = _login_tenant(
                    client,
                    username=sample.accounts["李华"].username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )

                # 1) runAiListFilter：越权财务部与未知角色均落入 unresolved[]，不进 filter
                r_bad_pk = client.post(
                    "/api/v1/tenant/ai/list-filter",
                    headers=_auth(zm_tok),
                    json={"page_key": "unknown.page", "query": "研发部在职员工"},
                )
                assert r_bad_pk.status_code == 422
                assert r_bad_pk.json()["detail"]["fields"][0]["code"] == "ai_page_key_unknown"

                next_structured_output["args"] = {
                    "department_id": fin_dept_id,  # 超出张明可见范围
                    "role_id": str(uuid4()),  # 未知角色
                    "member_status": "active",
                    "explanation": "筛选财务部在职员工",
                    "unresolved": [],
                }
                r_lf = client.post(
                    "/api/v1/tenant/ai/list-filter",
                    headers=_auth(zm_tok),
                    json={
                        "page_key": "users.employees",
                        "query": "财务部不存在角色在职员工 E345",
                        "current_filter": {"keyword": "历史员工 E321"},
                    },
                )
                assert r_lf.status_code == 200, r_lf.text
                assert "E345" in captured_page_payloads[-1]
                assert "E321" not in captured_page_payloads[-1]
                lf_body = r_lf.json()
                assert "department_id" not in lf_body["filter"]
                assert "role_id" not in lf_body["filter"]
                assert lf_body["filter"].get("member_status") == "active"
                assert len(lf_body["unresolved"]) >= 2

                # 可见部门（研发部）可正常回填
                next_structured_output["args"] = {
                    "department_id": dev_dept_id,
                    "include_descendants": True,
                    "explanation": "筛选研发部员工",
                    "unresolved": [],
                }
                r_lf_ok = client.post(
                    "/api/v1/tenant/ai/list-filter",
                    headers=_auth(zm_tok),
                    json={"page_key": "users.employees", "query": "研发部员工"},
                )
                assert r_lf_ok.status_code == 200
                assert r_lf_ok.json()["filter"]["department_id"] == dev_dept_id

                # 2) runAiRecordSummary：列表摘要 + 单条摘要，外发载荷绝不含姓名/工号/用户名/邮箱/手机号
                captured_page_payloads.clear()
                next_structured_output["args"] = {"summary_markdown": "- 当前列表共 2 条可见员工记录，状态均正常。"}
                r_sum_list = client.post(
                    "/api/v1/tenant/ai/record-summary",
                    headers=_auth(zm_tok),
                    json={"page_key": "users.employees", "target": {"list_query": {"page_size": 20}}},
                )
                assert r_sum_list.status_code == 200, r_sum_list.text
                assert r_sum_list.json()["record_count"] >= 2
                sent_list = captured_page_payloads[-1]
                for forbidden in ("记录一", "记录二", "13800138001", "13800138002", "@example.com", "R1", "R2"):
                    assert forbidden not in sent_list
                assert _MASKED_PHONE_RE.search(sent_list) is None

                captured_page_payloads.clear()
                next_structured_output["args"] = {"summary_markdown": "- 该成员所属研发部，在职状态正常。"}
                r_sum_one = client.post(
                    "/api/v1/tenant/ai/record-summary",
                    headers=_auth(zm_tok),
                    json={"page_key": "users.employee", "target": {"record_id": r1_id}},
                )
                assert r_sum_one.status_code == 200, r_sum_one.text
                assert r_sum_one.json()["record_count"] == 1
                sent_one = captured_page_payloads[-1]
                for forbidden in ("记录一", "13800138001", "@example.com", "R1"):
                    assert forbidden not in sent_one

                # 3) runAiFormFill：解析可见部门/角色，绝不填 enforced/min_read_seconds/collaborators/employees
                next_structured_output["args"] = {
                    "title": "销售一部安全演练通知",
                    "summary": "请销售一部全员按时参加演练",
                    "level": "important",
                    "department_names": ["销售一部", "不存在的部门"],
                    "role_names": [],
                    "group_names": [],
                    "pinned": True,
                    "unresolved": [],
                }
                r_ff = client.post(
                    "/api/v1/tenant/ai/form-fill",
                    headers=_auth(adm_tok),
                    json={
                        "form_key": "announcements.edit",
                        "input": "发给销售一部和不存在的部门的重要演练通知，开启强制阅读且最短阅读30秒并添加协作者",
                    },
                )
                assert r_ff.status_code == 200, r_ff.text
                ff_body = r_ff.json()
                assert ff_body["values"]["title"] == "销售一部安全演练通知"
                assert any(d["department_id"] == dev_dept_id for d in ff_body["values"]["targets"]["departments"])
                assert ff_body["values"]["targets"]["employees"] == []
                for forbidden_field in ("enforced", "min_read_seconds", "collaborators"):
                    assert forbidden_field not in ff_body["values"]
                assert any("强制" in u for u in ff_body["unresolved"])
                assert any("不存在的部门" in u for u in ff_body["unresolved"])

                # 4) runAiWritingAssist：返回合法 TiptapDoc，不自动保存任何公告草稿
                before_ann_count = len(
                    client.get("/api/v1/tenant/announcements", headers=_auth(adm_tok)).json()["items"]
                )
                next_structured_output["args"] = {
                    "content_markdown": "### 演练安排\n\n- 上午 10:00 演练开始\n- 请提前保存工作",
                    "title_suggestion": "年度系统安全演练通知",
                    "summary_suggestion": "本周五上午 10 点开展安全演练。",
                }
                r_wa = client.post(
                    "/api/v1/tenant/ai/writing-assist",
                    headers=_auth(adm_tok),
                    json={
                        "form_key": "announcements.edit",
                        "mode": "draft",
                        "instruction": "起草一份安全演练通知",
                        "current": {"title": "", "level": "normal"},
                    },
                )
                assert r_wa.status_code == 200, r_wa.text
                wa_body = r_wa.json()
                assert wa_body["content"]["type"] == "doc"
                assert wa_body["title_suggestion"] == "年度系统安全演练通知"
                after_ann_count = len(
                    client.get("/api/v1/tenant/announcements", headers=_auth(adm_tok)).json()["items"]
                )
                assert after_ann_count == before_ann_count

                # 5) 缺少业务权限码：李华无 announcement:draft:edit -> form-fill 与 writing-assist 均返回 403
                assert (
                    client.post(
                        "/api/v1/tenant/ai/form-fill",
                        headers=_auth(lh_tok),
                        json={"form_key": "announcements.edit", "input": "发通知"},
                    ).status_code
                    == 403
                )
                assert (
                    client.post(
                        "/api/v1/tenant/ai/writing-assist",
                        headers=_auth(lh_tok),
                        json={
                            "form_key": "announcements.edit",
                            "mode": "draft",
                            "instruction": "写公告",
                            "current": {},
                        },
                    ).status_code
                    == 403
                )
        finally:
            asyncio.run(cleanup_golden_sample(sample))
