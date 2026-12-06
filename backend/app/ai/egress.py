"""AI 可外发字段白名单投影与自由文本 PII 正则脱敏纯函数（ADR 0010 / ADR 0014 §7.2 / #121 / #122）。

不注册为 AI 工具：外发防泄露过滤器由 AI 网关强制执行，严禁开放给 AI 智能体调用或绕过。
"""

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import replace
from types import MappingProxyType
from typing import Any, Final

from pydantic import BaseModel
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelRequestPart,
    ModelResponse,
    ModelResponsePart,
    RetryFeedbackPart,
    TextPart,
    ToolReturnPart,
    UserPromptPart,
)

from app.db.ai_enums import AiScene

# UUID 保护占位，避免 12 位尾段十六进制恰好命中手机号模式
_UUID_RE: Final[re.Pattern[str]] = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)

# 凭据模式：Bearer 令牌、sk-/pk-/ghp-/xox* 等常见密钥前缀与键值样式
_BEARER_CRED_RE: Final[re.Pattern[str]] = re.compile(r"\bBearer\s+[A-Za-z0-9._\-+/=]{8,}", re.IGNORECASE)
_PREFIXED_SECRET_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<![A-Za-z0-9_-])(?:sk|pk|rk|ak|ghp|gho|ghu|ghs|glpat|xox[baprs])-[A-Za-z0-9._-]{8,}(?![A-Za-z0-9_-])"
)
_KV_SECRET_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:api[_-]?key|access[_-]?token|refresh[_-]?token|secret[_-]?key|client[_-]?secret)\s*[:=]\s*['\"]?[A-Za-z0-9._\-+/=]{12,}['\"]?",
    re.IGNORECASE,
)

# 邮箱
_EMAIL_RE: Final[re.Pattern[str]] = re.compile(r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")

# 中国大陆 18 位与 15 位身份证号
_ID_CARD_18_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<!\d)[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)"
)
_ID_CARD_15_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<!\d)[1-9]\d{5}\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}(?!\d)"
)

# 银行卡候选（13–19 位连续数字或空格/短横分组，经 Luhn 校验后才替换）
_BANK_CARD_CANDIDATE_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<!\d)(?:\d{4}[\s-]){2,4}\d{1,4}(?!\d)|(?<!\d)\d{13,19}(?!\d)"
)
_TIMESTAMP_LIKE_RE: Final[re.Pattern[str]] = re.compile(r"^\d{4}-\d{2}-\d{2}(?:[\sT]\d{2}:\d{2}(?::\d{2})?)?$")

# 中国大陆手机号（明文与 1xx****xxxx 掩码形态均替换为 [手机号]）
_PHONE_PLAIN_RE: Final[re.Pattern[str]] = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_PHONE_MASKED_RE: Final[re.Pattern[str]] = re.compile(r"(?<!\d)1\d{2}[*＊]{4}\d{4}(?!\d)")

# 任何场景都严禁外发的硬红线字段名（无论嵌套层级）
FORBIDDEN_EGRESS_KEYS: Final[frozenset[str]] = frozenset(
    {
        "phone",
        "mobile",
        "phone_level",
        "email",
        "id_card",
        "bank_card",
        "password",
        "password_hash",
        "initial_password",
        "api_key",
        "api_key_ciphertext",
        "secret",
        "token",
        "access_token",
        "refresh_token",
        "storage_key",
        "file_path",
        "attachments",
        "collaborators",
    }
)

# record_summary 额外严禁外发的个人身份标识字段
_SUMMARY_FORBIDDEN_KEYS: Final[frozenset[str]] = frozenset(
    {
        "display_name",
        "name",
        "employee_no",
        "username",
        "login",
        "employee_id",
        "account_id",
    }
)

# ADR 0014 §7.2 五场景可外发字段白名单（未登记字段一律删除）
EGRESS_WHITELIST: Final[Mapping[AiScene, frozenset[str]]] = MappingProxyType(
    {
        AiScene.LIST_FILTER: frozenset(
            {
                "query",
                "page_key",
                "filter_schema",
                "field",
                "label",
                "type",
                "enum_values",
                "description",
                "visible_departments",
                "departments",
                "department_id",
                "name",
                "selectable",
                "children",
                "available_roles",
                "roles",
                "role_id",
                "current_filter",
                "keyword",
                "include_descendants",
                "member_status",
                "sort",
            }
        ),
        AiScene.RECORD_SUMMARY: frozenset(
            {
                "page_key",
                "record_count",
                "total",
                "records",
                "record",
                "primary_department",
                "department_name",
                "part_time_departments",
                "position",
                "roles",
                "role_names",
                "member_status",
                "last_login_at",
                "stats",
                "status",
                "action",
                "occurred_at",
                "count",
                "by_department",
                "by_status",
                "by_role",
            }
        ),
        AiScene.ANNOUNCEMENT_DRAFT: frozenset(
            {
                "mode",
                "instruction",
                "title",
                "summary",
                "level",
                "target_names",
                "target_departments",
                "target_roles",
                "target_groups",
                "all_members",
                "content_markdown",
            }
        ),
        AiScene.FORM_FILL: frozenset(
            {
                "form_key",
                "form_schema",
                "field",
                "label",
                "type",
                "enum_values",
                "description",
                "rules",
                "user_input",
                "current_values",
                "title",
                "summary",
                "level",
                "targets",
                "all",
                "departments",
                "department_id",
                "include_descendants",
                "roles",
                "groups",
                "scheduled_at",
                "expires_at",
                "pinned",
                "available_options",
                "id",
                "name",
                "subtitle",
            }
        ),
        AiScene.ASSISTANT_CHAT: frozenset(
            {
                "query",
                "route_name",
                "selected_type",
                "selected_ids",
                "selected_count",
                "filter_keys",
                "employee_id",
                "employee_no",
                "display_name",
                "primary_department",
                "department_id",
                "name",
                "position",
                "roles",
                "role_id",
                "member_status",
                "last_login_at",
                "total",
                "items",
                "announcement_id",
                "title",
                "summary",
                "content_markdown",
                "version",
                "status",
                "updated_at",
                "message",
                "ok",
                "code",
                "error",
                "confirmation_id",
                "level",
                "pinned",
            }
        ),
    }
)


def passes_luhn(digits: str) -> bool:
    """标准 Luhn 校验算法（用于甄别银行卡号，降低普通长数字误杀率）。"""
    if not digits.isdigit() or not (13 <= len(digits) <= 19):
        return False
    total = 0
    reverse_digits = digits[::-1]
    for idx, ch in enumerate(reverse_digits):
        n = ord(ch) - 48
        if idx % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


def _replace_bank_card(match: re.Match[str]) -> str:
    raw = match.group(0)
    if _TIMESTAMP_LIKE_RE.fullmatch(raw):
        return raw
    digits = re.sub(r"[\s-]", "", raw)
    if passes_luhn(digits):
        return "[银行卡号]"
    return raw


def scrub_pii_text(text: str) -> str:
    """自由文本 PII 正则脱敏纯函数：凭据、邮箱、15/18 位身份证、Luhn 银行卡、明文及掩码手机号。"""
    if not text:
        return text

    # 保护标准 UUID 不受数字模式误匹配
    protected_uuids: list[str] = []

    def _stash_uuid(match: re.Match[str]) -> str:
        idx = len(protected_uuids)
        protected_uuids.append(match.group(0))
        return f"\x00UUID{idx}\x00"

    result = _UUID_RE.sub(_stash_uuid, text)
    result = _BEARER_CRED_RE.sub("[凭据]", result)
    result = _KV_SECRET_RE.sub("[凭据]", result)
    result = _PREFIXED_SECRET_RE.sub("[凭据]", result)
    result = _EMAIL_RE.sub("[邮箱]", result)
    result = _ID_CARD_18_RE.sub("[身份证号]", result)
    result = _ID_CARD_15_RE.sub("[身份证号]", result)
    result = _BANK_CARD_CANDIDATE_RE.sub(_replace_bank_card, result)
    result = _PHONE_MASKED_RE.sub("[手机号]", result)
    result = _PHONE_PLAIN_RE.sub("[手机号]", result)

    for idx, original_uuid in enumerate(protected_uuids):
        result = result.replace(f"\x00UUID{idx}\x00", original_uuid)
    return result


def _project_value(
    value: object,
    *,
    allowed_keys: frozenset[str],
    forbidden_keys: frozenset[str],
) -> object:
    if isinstance(value, BaseModel):
        value = value.model_dump(mode="json")
    if isinstance(value, str):
        return scrub_pii_text(value)
    if isinstance(value, Mapping):
        projected: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if key_str in forbidden_keys or key_str not in allowed_keys:
                continue
            projected[key_str] = _project_value(v, allowed_keys=allowed_keys, forbidden_keys=forbidden_keys)
        return projected
    if isinstance(value, (list, tuple)):
        return [_project_value(item, allowed_keys=allowed_keys, forbidden_keys=forbidden_keys) for item in value]
    return value


def project_for_egress(
    scene: AiScene,
    payload: BaseModel | Mapping[str, Any],
    *,
    extra_allowed_keys: frozenset[str] | None = None,
) -> dict[str, Any]:
    """按场景白名单投影结构化载荷并脱敏所有字符串（未登记字段一律剔除）。"""
    allowed = EGRESS_WHITELIST[scene]
    if extra_allowed_keys is not None:
        # 与工具出参白名单取交集，确保双层白名单同时生效
        allowed = allowed & extra_allowed_keys
    forbidden = FORBIDDEN_EGRESS_KEYS
    if scene is AiScene.RECORD_SUMMARY:
        forbidden = forbidden | _SUMMARY_FORBIDDEN_KEYS
    raw = payload.model_dump(mode="json") if isinstance(payload, BaseModel) else dict(payload)
    result = _project_value(raw, allowed_keys=allowed, forbidden_keys=forbidden)
    assert isinstance(result, dict)
    return result


def _scrub_tool_return_content(scene: AiScene, content: object) -> object:
    if isinstance(content, BaseModel):
        return project_for_egress(scene, content)
    if isinstance(content, Mapping):
        return project_for_egress(scene, content)
    if isinstance(content, list):
        allowed = EGRESS_WHITELIST[scene]
        extra_forbidden = _SUMMARY_FORBIDDEN_KEYS if scene is AiScene.RECORD_SUMMARY else frozenset()
        forbidden = FORBIDDEN_EGRESS_KEYS | extra_forbidden
        return _project_value(content, allowed_keys=allowed, forbidden_keys=forbidden)
    if isinstance(content, str):
        stripped = content.strip()
        if stripped.startswith(("{", "[")):
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                return scrub_pii_text(content)
            if isinstance(parsed, Mapping):
                return json.dumps(project_for_egress(scene, parsed), ensure_ascii=False)
            if isinstance(parsed, list):
                allowed = EGRESS_WHITELIST[scene]
                forbidden = FORBIDDEN_EGRESS_KEYS | (
                    _SUMMARY_FORBIDDEN_KEYS if scene is AiScene.RECORD_SUMMARY else frozenset()
                )
                return json.dumps(
                    _project_value(parsed, allowed_keys=allowed, forbidden_keys=forbidden),
                    ensure_ascii=False,
                )
        return scrub_pii_text(content)
    return content


def _scrub_user_content(scene: AiScene, content: object) -> object:
    if isinstance(content, str):
        if scene is not AiScene.ASSISTANT_CHAT:
            stripped = content.strip()
            if stripped.startswith("{"):
                try:
                    parsed = json.loads(stripped)
                except json.JSONDecodeError:
                    return scrub_pii_text(content)
                if isinstance(parsed, Mapping):
                    return json.dumps(project_for_egress(scene, parsed), ensure_ascii=False)
        return scrub_pii_text(content)
    if isinstance(content, Sequence) and not isinstance(content, (bytes, bytearray)):
        return [scrub_pii_text(item) if isinstance(item, str) else item for item in content]
    return content


def _scrub_request_part(scene: AiScene, part: ModelRequestPart) -> ModelRequestPart:
    if isinstance(part, UserPromptPart):
        return replace(part, content=_scrub_user_content(scene, part.content))
    if isinstance(part, ToolReturnPart):
        return replace(part, content=_scrub_tool_return_content(scene, part.content))
    if isinstance(part, RetryFeedbackPart):
        if isinstance(part.content, str):
            return replace(part, content=scrub_pii_text(part.content))
        return part
    return part


def _scrub_response_part(part: ModelResponsePart) -> ModelResponsePart:
    if isinstance(part, TextPart):
        return replace(part, content=scrub_pii_text(part.content))
    return part


def filter_for_egress(scene: AiScene, messages: Sequence[ModelMessage]) -> list[ModelMessage]:
    """在交给外部供应商模型对象前对完整消息列表执行可外发白名单投影与 PII 正则脱敏。"""
    filtered: list[ModelMessage] = []
    for msg in messages:
        if isinstance(msg, ModelRequest):
            new_parts = [_scrub_request_part(scene, part) for part in msg.parts]
            new_instructions = (
                scrub_pii_text(msg.instructions) if isinstance(msg.instructions, str) else msg.instructions
            )
            filtered.append(replace(msg, parts=new_parts, instructions=new_instructions))
        elif isinstance(msg, ModelResponse):
            new_parts = [_scrub_response_part(part) for part in msg.parts]
            filtered.append(replace(msg, parts=new_parts))
        else:
            filtered.append(msg)
    return filtered


def count_message_chars(messages: Sequence[ModelMessage]) -> int:
    """估算经过滤消息的总字符数（供额度预留字符数 ÷ 2 口径使用）。"""
    total = 0
    for msg in messages:
        for part in msg.parts:
            content = getattr(part, "content", None)
            if isinstance(content, str):
                total += len(content)
            elif isinstance(content, (dict, list)):
                total += len(json.dumps(content, ensure_ascii=False))
            elif content is not None:
                total += len(str(content))
            args = getattr(part, "args", None)
            if isinstance(args, str):
                total += len(args)
            elif isinstance(args, dict):
                total += len(json.dumps(args, ensure_ascii=False))
    return total


__all__ = [
    "EGRESS_WHITELIST",
    "FORBIDDEN_EGRESS_KEYS",
    "count_message_chars",
    "filter_for_egress",
    "passes_luhn",
    "project_for_egress",
    "scrub_pii_text",
]
