"""AI 外发网关 filter_for_egress：按部件类型脱敏历史消息，未登记的部件类型一律拒绝外发（fail-closed）。"""

import json
import typing

import pydantic_core
import pytest
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelRequestPart,
    ModelResponse,
    ModelResponsePart,
    RetryFeedbackPart,
    RetryInfo,
    SystemPromptPart,
    TextPart,
    ThinkingPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)

from app.ai.egress import (
    ALLOWED_EGRESS_REQUEST_PARTS,
    ALLOWED_EGRESS_RESPONSE_PARTS,
    UnsupportedEgressPartError,
    filter_for_egress,
)
from app.core.redaction import REDACTED_VALUE
from app.db.ai_enums import AiScene

# 本项目不使用的部件：语音、工具检索、能力加载、上下文压缩、文件、指令基线快照与能力记录。
# pydantic-ai 升级新增部件时本清单与白名单都不包含它，下方枚举测试会失败，迫使先登记脱敏规则。
_REJECTED_REQUEST_PART_NAMES = frozenset(
    {
        "SpeechPart",
        "ToolSearchReturnPart",
        "LoadCapabilityReturnPart",
        "RetryPromptPart",
        "CapabilityLoadDeltaPart",
        "InstructionBaselinePart",
        "CompactionPart",
        "CapabilityPart",
    }
)
_REJECTED_RESPONSE_PART_NAMES = frozenset(
    {
        "ToolSearchCallPart",
        "LoadCapabilityCallPart",
        "NativeToolSearchCallPart",
        "NativeToolSearchReturnPart",
        "CompactionPart",
        "FilePart",
        "SpeechPart",
    }
)

_STRUCTURED_ERRORS: list[pydantic_core.ErrorDetails] = [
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


def _union_members(union: object) -> set[type]:
    """展开 pydantic-ai 的判别联合（Annotated[Union[Annotated[cls, Tag], ...], Discriminator]）。"""
    inner_union = typing.get_args(union)[0]
    return {typing.get_args(member)[0] for member in typing.get_args(inner_union)}


def _bare_part(part_type: type) -> object:
    """只构造出精确类型的空实例（不经过 __init__），并绕过消息构造期校验直接塞入消息，以验证网关按类型拒绝。"""
    return object.__new__(part_type)


def _request_with(part: object) -> ModelRequest:
    msg = ModelRequest(parts=[])
    msg.parts = [typing.cast(ModelRequestPart, part)]
    return msg


def _response_with(part: object) -> ModelResponse:
    msg = ModelResponse(parts=[])
    msg.parts = [typing.cast(ModelResponsePart, part)]
    return msg


def _egress_request(*parts: ModelRequestPart) -> ModelRequest:
    filtered = filter_for_egress(AiScene.ASSISTANT_CHAT, [ModelRequest(parts=list(parts))])
    assert len(filtered) == 1
    assert isinstance(filtered[0], ModelRequest)
    return filtered[0]


def _egress_response(*parts: ModelResponsePart) -> ModelResponse:
    filtered = filter_for_egress(AiScene.ASSISTANT_CHAT, [ModelResponse(parts=list(parts))])
    assert len(filtered) == 1
    assert isinstance(filtered[0], ModelResponse)
    return filtered[0]


# ── 未登记部件一律拒绝 ──


def test_every_request_and_response_part_type_is_either_allowlisted_or_explicitly_rejected() -> None:
    request_members = _union_members(ModelRequestPart)
    response_members = _union_members(ModelResponsePart)
    assert request_members >= ALLOWED_EGRESS_REQUEST_PARTS, "白名单含有已不在联合中的请求部件"
    assert response_members >= ALLOWED_EGRESS_RESPONSE_PARTS, "白名单含有已不在联合中的响应部件"
    assert {cls.__name__ for cls in request_members - ALLOWED_EGRESS_REQUEST_PARTS} == _REJECTED_REQUEST_PART_NAMES
    assert {cls.__name__ for cls in response_members - ALLOWED_EGRESS_RESPONSE_PARTS} == _REJECTED_RESPONSE_PART_NAMES


@pytest.mark.parametrize(
    "part_type",
    sorted(_union_members(ModelRequestPart) - ALLOWED_EGRESS_REQUEST_PARTS, key=lambda cls: cls.__qualname__),
    ids=lambda cls: cls.__qualname__,
)
def test_unlisted_request_part_is_rejected(part_type: type) -> None:
    with pytest.raises(UnsupportedEgressPartError, match=part_type.__qualname__):
        filter_for_egress(AiScene.ASSISTANT_CHAT, [_request_with(_bare_part(part_type))])


@pytest.mark.parametrize(
    "part_type",
    sorted(_union_members(ModelResponsePart) - ALLOWED_EGRESS_RESPONSE_PARTS, key=lambda cls: cls.__qualname__),
    ids=lambda cls: cls.__qualname__,
)
def test_unlisted_response_part_is_rejected(part_type: type) -> None:
    with pytest.raises(UnsupportedEgressPartError, match=part_type.__qualname__):
        filter_for_egress(AiScene.ASSISTANT_CHAT, [_response_with(_bare_part(part_type))])


def test_subclass_of_allowlisted_part_is_rejected_by_exact_type_match() -> None:
    subclass = next(cls for cls in _union_members(ModelRequestPart) if cls.__name__ == "ToolSearchReturnPart")
    assert issubclass(subclass, ToolReturnPart)
    with pytest.raises(UnsupportedEgressPartError):
        filter_for_egress(AiScene.ASSISTANT_CHAT, [_request_with(_bare_part(subclass))])


def test_unknown_message_kind_is_rejected() -> None:
    with pytest.raises(UnsupportedEgressPartError):
        filter_for_egress(AiScene.ASSISTANT_CHAT, [typing.cast(ModelMessage, object())])


# ── 请求部件脱敏 ──


def test_system_prompt_content_and_metadata_are_redacted() -> None:
    req = _egress_request(
        SystemPromptPart(
            content="系统上下文：运维邮箱 ops@corp.example.com，连接串 postgresql://admin:S3cr3tPass@db.internal:5432/app",
            metadata={"note": "手机号 13900139000", "api_key": "shortkey"},
        )
    )
    part = req.parts[0]
    assert isinstance(part, SystemPromptPart)
    assert "[邮箱]" in part.content
    assert "postgresql://[凭据]@db.internal:5432/app" in part.content
    assert part.metadata == {"note": "手机号 [手机号]", "api_key": REDACTED_VALUE}


def test_user_prompt_and_request_instructions_are_redacted() -> None:
    filtered = filter_for_egress(
        AiScene.ASSISTANT_CHAT,
        [
            ModelRequest(
                parts=[UserPromptPart(content="请帮我查询 13812345678 的员工状态")],
                instructions="指令：不要泄露 ghp-abcdef1234567890",
            )
        ],
    )
    req = filtered[0]
    assert isinstance(req, ModelRequest)
    assert "13812345678" not in repr(req.parts)
    assert req.instructions is not None
    assert "ghp-abcdef1234567890" not in req.instructions


def test_structured_retry_feedback_keeps_shape_but_redacts_values() -> None:
    req = _egress_request(
        RetryFeedbackPart(
            content=_STRUCTURED_ERRORS, retry=RetryInfo(cause="validation_error", attempt=1, max_retries=2)
        )
    )
    part = req.parts[0]
    assert isinstance(part, RetryFeedbackPart)
    assert isinstance(part.content, list)
    assert part.content[0]["loc"] == ("query", 0)
    assert "[手机号]" in part.content[0]["msg"]
    assert "[邮箱]" in part.content[0]["msg"]
    assert "[手机号]" in str(part.content[0]["input"])
    assert "[凭据]" in str(part.content[0]["input"])
    assert part.content[1]["input"] == REDACTED_VALUE
    # 清洗后仍可被 Pydantic AI 正常渲染为模型反馈文本
    rendered = part.model_response()
    assert "[手机号]" in rendered
    assert "shortpw" not in rendered


def test_text_retry_feedback_is_redacted() -> None:
    req = _egress_request(
        RetryFeedbackPart(
            content="校验失败：密钥 sk-live-secret9876543210 与身份证 11010519900307123X 不得外发",
            retry=RetryInfo(cause="model_retry", attempt=2, max_retries=2),
        )
    )
    part = req.parts[0]
    assert isinstance(part, RetryFeedbackPart)
    assert part.content == "校验失败：密钥 [凭据] 与身份证 [身份证号] 不得外发"


def test_retried_tool_return_error_details_are_redacted() -> None:
    req = _egress_request(
        ToolReturnPart(
            tool_name="employee_search", tool_call_id="tc-retried", outcome="retried", content=_STRUCTURED_ERRORS
        )
    )
    part = req.parts[0]
    assert isinstance(part, ToolReturnPart)
    assert part.outcome == "retried"
    rendered = part.model_response_str()
    assert "13812345678" not in rendered
    assert "shortpw" not in rendered


# ── 响应部件脱敏 ──


def test_thinking_content_is_redacted_and_signature_kept() -> None:
    resp = _egress_response(
        ThinkingPart(
            content="思考过程：用户提到 13812345678、邮箱 li.si@corp.example.com 与密钥 sk-proj-1234567890abcdef",
            id="think-1",
            signature="sig-keep-intact",
        )
    )
    part = resp.parts[0]
    assert isinstance(part, ThinkingPart)
    assert part.signature == "sig-keep-intact"
    assert part.content == "思考过程：用户提到 [手机号]、邮箱 [邮箱] 与密钥 [凭据]"


def test_text_response_is_redacted() -> None:
    part = _egress_response(TextPart(content="回复：已处理 13812345678")).parts[0]
    assert isinstance(part, TextPart)
    assert part.content == "回复：已处理 [手机号]"


def test_tool_call_dict_args_are_redacted_recursively() -> None:
    part = _egress_response(
        ToolCallPart(
            tool_name="announcement_update_draft",
            tool_call_id="tc-dict",
            args={
                "title": "联系 13812345678 与 a@b.com",
                "password": "short",
                "nested": {"dsn": "https://key123@glitchtip.internal/1", "safe": "保留文本"},
            },
        )
    ).parts[0]
    assert isinstance(part, ToolCallPart)
    assert part.args == {
        "title": "联系 [手机号] 与 [邮箱]",
        "password": REDACTED_VALUE,
        "nested": {"dsn": REDACTED_VALUE, "safe": "保留文本"},
    }


def test_tool_call_json_string_args_are_redacted_and_stay_json() -> None:
    part = _egress_response(
        ToolCallPart(
            tool_name="announcement_update_draft",
            tool_call_id="tc-json-str",
            args=json.dumps(
                {"summary": "负责人 13711112222 邮箱 boss@corp.example.com", "api_key": "plain-short-key"},
                ensure_ascii=False,
            ),
        )
    ).parts[0]
    assert isinstance(part, ToolCallPart)
    assert isinstance(part.args, str)
    assert json.loads(part.args) == {"summary": "负责人 [手机号] 邮箱 [邮箱]", "api_key": REDACTED_VALUE}


def test_tool_call_malformed_json_args_are_redacted_as_text() -> None:
    part = _egress_response(
        ToolCallPart(
            tool_name="broken_call",
            tool_call_id="tc-malformed-str",
            args='{"broken_json": "手机号 13612345678 sk-broken123456789',
        )
    ).parts[0]
    assert isinstance(part, ToolCallPart)
    assert part.args == '{"broken_json": "手机号 [手机号] [凭据]'
