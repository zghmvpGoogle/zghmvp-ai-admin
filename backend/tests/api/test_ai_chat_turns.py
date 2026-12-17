"""对话跨请求的事务边界，通过真实 HTTP 接口、临时双库和本地模型验证。"""

import asyncio
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch
from uuid import UUID

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic_ai.exceptions import RunCancelled, RunTimedOut
from pydantic_ai.messages import ModelMessage, ModelResponse, PartStartEvent, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo
from sqlalchemy import select

from app.ai.protocol import AdminVercelAIAdapter
from app.core.ai_deps import get_ai_extra_tools, get_ai_inner_model_builder
from app.core.errors import ErrorCode
from app.db.ai_enums import AiConfirmationDecision, AiConfirmationOutcome, AiConfirmationState, AiRunStatus
from app.db.tenant.ai import AiConfirmation, AiConversation, AiMessage, AiRun
from app.main import create_app
from app.tenancy import open_tenant_session
from tests.ai_overrides import set_ai_override
from tests.api.test_ai_chat_confirmations_and_retention_api import (
    _auth,
    _build_settings,
    _login_tenant,
    _make_streaming_model,
    _make_test_confirm_write_tool,
    _parse_sse_events,
    _seed_ai_chat_route,
    _ui_user_msg,
)
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import (
    GOLDEN_ACCOUNT_PASSWORD,
    GoldenTenantSample,
    build_golden_sample,
    cleanup_golden_sample,
)

_CONVERSATIONS = "/api/v1/tenant/ai/conversations"


@pytest.fixture
def chat_case(platform_admin_url: str, tmp_path: Path) -> Iterator[tuple[FastAPI, GoldenTenantSample]]:
    with temporary_platform_database(platform_admin_url) as (_, url):
        sample = asyncio.run(build_golden_sample(url))
        try:
            settings = _build_settings(url, tmp_path)
            asyncio.run(_seed_ai_chat_route(url, enc_key=settings.config_encryption_key.get_secret_value()))
            yield create_app(settings=settings), sample.tenants["A"]
        finally:
            asyncio.run(cleanup_golden_sample(sample))


def _login(client: TestClient, tenant: GoldenTenantSample) -> dict[str, str]:
    return _auth(
        _login_tenant(
            client,
            username=tenant.initial_admin_username,
            password=GOLDEN_ACCOUNT_PASSWORD,
            tenant_id=tenant.tenant_id,
        )
    )


@pytest.mark.parametrize("last_decision", [AiConfirmationDecision.REJECTED, AiConfirmationDecision.PENDING])
def test_direct_resume_after_session_change(
    chat_case: tuple[FastAPI, GoldenTenantSample], last_decision: AiConfirmationDecision
) -> None:
    """新会话未经过详情或保存决定，直接续跑也要持久化整批作废及卡片，重试保持同一个终态。"""
    app, tenant = chat_case
    executed: list[dict[str, Any]] = []
    calls = 0

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        nonlocal calls
        calls += 1
        return ModelResponse(
            parts=[
                ToolCallPart("test_confirm_write_op", {"op_key": key, "note": "对照"}, tool_call_id=key)
                for key in ("one", "two")
            ]
        )

    set_ai_override(app, get_ai_inner_model_builder, lambda _target, _timeout: (_make_streaming_model(respond), None))
    set_ai_override(app, get_ai_extra_tools, (_make_test_confirm_write_tool(executed),))
    with TestClient(app) as client:
        original = _login(client, tenant)
        base = _CONVERSATIONS
        cid = UUID(client.post(base, headers=original).json()["conversation_id"])
        path = f"{base}/{cid}/chat"
        first = client.post(path, headers=original, json={"messages": [_ui_user_msg("两项操作")]})
        assert first.status_code == 200, first.text
        cards = [e["data"] for e in _parse_sse_events(first.text) if e.get("type") == "data-ai-confirmation"]
        assert len(cards) == 2
        decisions = {}
        for card, decision in zip(cards, (AiConfirmationDecision.APPROVED, last_decision), strict=True):
            identifier = UUID(card["confirmation_id"])
            decisions[identifier] = decision
            if decision is AiConfirmationDecision.PENDING:
                continue
            saved = client.post(
                f"/api/v1/tenant/ai/confirmations/{identifier}/decision",
                headers=original,
                json={"decision": "approve" if decision is AiConfirmationDecision.APPROVED else "reject"},
            )
            assert saved.status_code == 200, saved.text
            assert saved.json()["batch_complete"] is (len(decisions) == 2)

        async def verify() -> None:
            async with (
                app.state.platform_session_factory() as platform,
                open_tenant_session(
                    tenant.tenant_id, platform_session=platform, engine_pool=app.state.tenant_engine_pool
                ) as db,
            ):
                conv = await db.get(AiConversation, cid)
                assert conv is not None
                assert conv.active_run_id is None
                assert conv.active_run_lease_until is None
                parent = (await db.scalars(select(AiRun).where(AiRun.conversation_id == cid))).one()
                assert parent.status is AiRunStatus.STOPPED
                assert parent.finish_reason == "session_changed"
                assert parent.finished_at is not None
                rows = (await db.scalars(select(AiConfirmation).where(AiConfirmation.paused_run_id == parent.id))).all()
                assert {row.id for row in rows} == set(decisions)
                for row in rows:
                    assert row.decision is decisions[row.id]
                    assert row.consumed_at is None
                    assert (row.decided_at is None) is (row.decision is AiConfirmationDecision.PENDING)
                    assert row.state is AiConfirmationState.VOID
                    assert row.outcome is AiConfirmationOutcome.INVALID
                    assert row.void_reason == "session_changed"
                    assert row.card_payload is not None
                    assert row.card_payload["state"] == row.state.value
                    assert row.card_payload["decision"] == row.decision.value
                    assert row.card_payload["outcome"] == row.outcome.value
                    assert row.card_payload["void_reason"] == row.void_reason

        current = _login(client, tenant)
        assert client.portal is not None
        for _ in range(2):
            result = client.post(path, headers=current, json={"messages": [], "trigger": "resume-approval"})
            assert result.status_code == 409
            assert result.json()["code"] == ErrorCode.AI_CONFIRMATION_INVALID
            assert result.json()["detail"]["reason"] == "session_changed"
            assert calls == 1
            assert executed == []
            client.portal.call(verify)


@pytest.mark.parametrize(("interruption", "reason"), [(RunCancelled, "cancelled"), (RunTimedOut, "run_timeout")])
def test_chat_sdk_interruption(
    chat_case: tuple[FastAPI, GoldenTenantSample], interruption: type[RunCancelled], reason: str
) -> None:
    """在原生事件流中途注入 SDK 终止信号，经过实际适配器、结算与 HTTP 编码。"""
    app, tenant = chat_case

    async def interrupted(**kwargs: object) -> AsyncIterator[PartStartEvent]:
        yield PartStartEvent(index=0, part=TextPart(content="未完成的回复"))
        raise interruption("模拟中断")

    with TestClient(app) as client:
        headers = _login(client, tenant)
        cid = UUID(client.post(_CONVERSATIONS, headers=headers).json()["conversation_id"])
        with patch.object(AdminVercelAIAdapter, "run_stream_native", side_effect=interrupted):
            response = client.post(
                f"{_CONVERSATIONS}/{cid}/chat", headers=headers, json={"messages": [_ui_user_msg("中断")]}
            )
        assert response.status_code == 200, response.text
        events = _parse_sse_events(response.text)
        assert sum(e["type"] == "abort" for e in events) == 1
        assert not any(e["type"] in {"finish", "data-ai-confirmation"} for e in events)
        errors = [e["data"] for e in events if e["type"] == "data-ai-error"]
        if interruption is RunTimedOut:
            (error,) = errors
            assert error["code"] == ErrorCode.AI_UNAVAILABLE
            assert error["detail"]["reason"] == reason
        else:
            assert errors == []

        async def verify() -> None:
            async with (
                app.state.platform_session_factory() as platform,
                open_tenant_session(
                    tenant.tenant_id, platform_session=platform, engine_pool=app.state.tenant_engine_pool
                ) as db,
            ):
                conv = await db.get(AiConversation, cid)
                assert conv is not None
                assert conv.active_run_id is None
                assert conv.active_run_lease_until is None
                run = (await db.scalars(select(AiRun).where(AiRun.conversation_id == cid))).one()
                assert run.status is AiRunStatus.STOPPED
                assert run.finish_reason == reason
                assert run.finished_at is not None
                assert await db.scalar(select(AiMessage.id).where(AiMessage.conversation_id == cid)) is None

        assert client.portal is not None
        client.portal.call(verify)
