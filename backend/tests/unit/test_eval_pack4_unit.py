"""评估报告第四批修复（E-06 / E-09 / PR #191 跟进项）纯单元测试（无需外部数据库）。"""

import inspect
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import cast
from uuid import uuid4

import pydantic_core
import pytest
from fastapi import FastAPI
from fastapi.requests import Request
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    RetryFeedbackPart,
    RetryInfo,
    SystemPromptPart,
    TextPart,
    ThinkingPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)

from app.ai.egress import filter_for_egress
from app.core.deps import get_tenant_engine_pool
from app.core.errors import ErrorResponse
from app.core.redaction import REDACTED_VALUE
from app.db.ai_enums import AiScene
from app.main import app as fastapi_app
from app.modules.announcements.publish_service import _fmt_dt
from app.modules.audit.service import _format_ts_shanghai
from app.modules.exports.service import build_watermark_text, format_export_datetime
from app.modules.tenants import service as tenants_service
from app.tenancy.routing import TenantEnginePool


def test_e06_filter_for_egress_redacts_tool_call_thinking_retry_feedback_and_system_parts() -> None:
    """E-06：多轮历史 ToolCallPart.args、ThinkingPart.content、结构化重试与 SystemPromptPart 全面脱敏。"""
    structured_errors: list[pydantic_core.ErrorDetails] = [
        {
            "type": "string_pattern_mismatch",
            "loc": ("query", 0),
            "msg": "Invalid input for user 13812345678 email zhang@corp.example.com",
            "input": "联系 138****5678 或 Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.signature123456",
        },
        {
            "type": "string_too_short",
            "loc": ("body", "password"),
            "msg": "String should have at least 12 characters",
            "input": "shortpw",
        },
    ]

    messages: list[ModelMessage] = [
        ModelRequest(
            parts=[
                SystemPromptPart(
                    content="系统上下文：运维邮箱 ops@corp.example.com，连接串 postgresql://admin:S3cr3tPass@db.internal:5432/app",
                    metadata={"note": "手机号 13900139000", "api_key": "shortkey"},
                ),
                UserPromptPart(content="请帮我查询 13812345678 的员工状态"),
                RetryFeedbackPart(
                    content=structured_errors,
                    retry=RetryInfo(cause="validation_error", attempt=1, max_retries=2),
                ),
                RetryFeedbackPart(
                    content="校验失败：密钥 sk-live-secret9876543210 与身份证 11010519900307123X 不得外发",
                    retry=RetryInfo(cause="model_retry", attempt=2, max_retries=2),
                ),
                ToolReturnPart(
                    tool_name="employee_search",
                    tool_call_id="tc-retried",
                    outcome="retried",
                    content=structured_errors,
                ),
            ],
            instructions="指令：不要泄露 ghp-abcdef1234567890",
        ),
        ModelResponse(
            parts=[
                ThinkingPart(
                    content=(
                        "思考过程：用户提到 13812345678、邮箱 li.si@corp.example.com 与密钥 sk-proj-1234567890abcdef"
                    ),
                    id="think-1",
                    signature="sig-keep-intact",
                ),
                ToolCallPart(
                    tool_name="announcement_update_draft",
                    tool_call_id="tc-dict",
                    args={
                        "title": "联系 13812345678 与 a@b.com",
                        "password": "short",
                        "nested": {"dsn": "https://key123@glitchtip.internal/1", "safe": "保留文本"},
                    },
                ),
                ToolCallPart(
                    tool_name="announcement_update_draft",
                    tool_call_id="tc-json-str",
                    args=json.dumps(
                        {
                            "summary": "负责人 13711112222 邮箱 boss@corp.example.com",
                            "api_key": "plain-short-key",
                        },
                        ensure_ascii=False,
                    ),
                ),
                ToolCallPart(
                    tool_name="broken_call",
                    tool_call_id="tc-malformed-str",
                    args='{"broken_json": "手机号 13612345678 sk-broken123456789',
                ),
                TextPart(content="回复：已处理 13812345678"),
            ]
        ),
    ]

    filtered = filter_for_egress(AiScene.ASSISTANT_CHAT, messages)
    assert len(filtered) == 2

    req = filtered[0]
    assert isinstance(req, ModelRequest)
    sys_part = req.parts[0]
    assert isinstance(sys_part, SystemPromptPart)
    assert "[邮箱]" in sys_part.content
    assert "postgresql://[凭据]@db.internal:5432/app" in sys_part.content
    assert sys_part.metadata == {"note": "手机号 [手机号]", "api_key": REDACTED_VALUE}

    rf_struct = req.parts[2]
    assert isinstance(rf_struct, RetryFeedbackPart)
    assert isinstance(rf_struct.content, list)
    assert rf_struct.content[0]["loc"] == ("query", 0)
    assert "[手机号]" in rf_struct.content[0]["msg"]
    assert "[邮箱]" in rf_struct.content[0]["msg"]
    assert "[手机号]" in str(rf_struct.content[0]["input"])
    assert "[凭据]" in str(rf_struct.content[0]["input"])
    assert rf_struct.content[1]["input"] == REDACTED_VALUE
    # 确保清洗后的结构化 RetryFeedbackPart 仍可被 Pydantic AI 正常序列化为模型反馈文本
    rendered_feedback = rf_struct.model_response()
    assert "[手机号]" in rendered_feedback
    assert "shortpw" not in rendered_feedback

    rf_str = req.parts[3]
    assert isinstance(rf_str, RetryFeedbackPart)
    assert rf_str.content == "校验失败：密钥 [凭据] 与身份证 [身份证号] 不得外发"

    tr_retried = req.parts[4]
    assert isinstance(tr_retried, ToolReturnPart)
    assert tr_retried.outcome == "retried"
    rendered_tool_retry = tr_retried.model_response_str()
    assert "13812345678" not in rendered_tool_retry
    assert "shortpw" not in rendered_tool_retry

    resp = filtered[1]
    assert isinstance(resp, ModelResponse)
    thinking = resp.parts[0]
    assert isinstance(thinking, ThinkingPart)
    assert thinking.signature == "sig-keep-intact"
    assert thinking.content == "思考过程：用户提到 [手机号]、邮箱 [邮箱] 与密钥 [凭据]"

    tc_dict = resp.parts[1]
    assert isinstance(tc_dict, ToolCallPart)
    assert tc_dict.args == {
        "title": "联系 [手机号] 与 [邮箱]",
        "password": REDACTED_VALUE,
        "nested": {"dsn": REDACTED_VALUE, "safe": "保留文本"},
    }

    tc_json = resp.parts[2]
    assert isinstance(tc_json, ToolCallPart)
    assert isinstance(tc_json.args, str)
    assert json.loads(tc_json.args) == {
        "summary": "负责人 [手机号] 邮箱 [邮箱]",
        "api_key": REDACTED_VALUE,
    }

    tc_malformed = resp.parts[3]
    assert isinstance(tc_malformed, ToolCallPart)
    assert tc_malformed.args == '{"broken_json": "手机号 [手机号] [凭据]'

    serialized_all = repr(filtered)
    for leaked in (
        "13812345678",
        "138****5678",
        "13900139000",
        "13711112222",
        "13612345678",
        "zhang@corp.example.com",
        "ops@corp.example.com",
        "li.si@corp.example.com",
        "boss@corp.example.com",
        "S3cr3tPass",
        "shortpw",
        "shortkey",
        "plain-short-key",
        "sk-live-secret9876543210",
        "sk-proj-1234567890abcdef",
        "sk-broken123456789",
        "11010519900307123X",
        "ghp-abcdef1234567890",
    ):
        assert leaked not in serialized_all


def test_e09_export_watermark_and_datetime_helpers_use_beijing_time() -> None:
    """E-09：跨零点 UTC 时间（17:30Z）在正式导出水印、公告明细与审计时间列统一转为次日北京时间（01:30 UTC+8）。"""
    cross_midnight_utc = datetime(2026, 12, 7, 17, 30, 45, tzinfo=UTC)

    assert format_export_datetime(None) == ""
    assert format_export_datetime(cross_midnight_utc) == "2026-12-08 01:30:45 (UTC+8)"
    assert _fmt_dt(None) == ""
    assert _fmt_dt(cross_midnight_utc) == "2026-12-08 01:30:45 (UTC+8)"
    assert _format_ts_shanghai(cross_midnight_utc) == "2026-12-08 01:30:45 (UTC+8)"

    wm = build_watermark_text(
        exporter_display_name="王芳",
        exporter_username="wangfang",
        tenant_name="华东集团",
        exported_at=cross_midnight_utc,
    )
    assert wm == "导出人：王芳（wangfang） 租户：华东集团 导出时间：2026-12-08 01:30:45 (UTC+8)"
    assert "2026-12-07" not in wm


def test_item6_and_item11_fail_fast_storage_root_and_engine_pool() -> None:
    """PR #191 跟进 #6/#11：删租户要求显式传 storage_root，且 get_tenant_engine_pool 未初始化直接抛错。"""
    assert not hasattr(tenants_service, "_resolve_optional_storage_root")

    del_sig = inspect.signature(tenants_service.delete_tenant_execute)
    assert del_sig.parameters["storage_root"].default is inspect.Parameter.empty

    drop_sig = inspect.signature(tenants_service.execute_tenant_database_drop)
    assert drop_sig.parameters["storage_root"].default is inspect.Parameter.empty

    uninitialized_app = FastAPI()
    uninitialized_req = cast(Request, SimpleNamespace(app=uninitialized_app))
    with pytest.raises(RuntimeError, match="租户库引擎池未初始化"):
        get_tenant_engine_pool(uninitialized_req)

    initialized_app = FastAPI()
    pool = TenantEnginePool()
    initialized_app.state.tenant_engine_pool = pool
    initialized_req = cast(Request, SimpleNamespace(app=initialized_app))
    assert get_tenant_engine_pool(initialized_req) is pool


def test_item10_me_tasks_openapi_contract_examples_cover_401_403_404() -> None:
    """PR #191 跟进 #10：/me/tasks 与 /me/tasks/{task_id} 的 OpenAPI 契约完整声明 401/403（及 404）错误样例。"""
    schema = fastapi_app.openapi()
    list_responses = schema["paths"]["/api/v1/me/tasks"]["get"]["responses"]
    get_responses = schema["paths"]["/api/v1/me/tasks/{task_id}"]["get"]["responses"]

    for code in ("401", "403"):
        example = list_responses[code]["content"]["application/json"]["example"]
        parsed = ErrorResponse.model_validate(example)
        assert parsed.message

    assert list_responses["403"]["content"]["application/json"]["example"]["code"] == "TENANT_UNAVAILABLE"

    for code in ("401", "403", "404"):
        example = get_responses[code]["content"]["application/json"]["example"]
        parsed = ErrorResponse.model_validate(example)
        assert parsed.message

    assert get_responses["403"]["content"]["application/json"]["example"]["code"] == "TENANT_UNAVAILABLE"
    assert get_responses["404"]["content"]["application/json"]["example"]["code"] == "NOT_FOUND"
    _ = uuid4()
