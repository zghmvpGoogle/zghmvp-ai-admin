"""AI 可外发字段白名单投影与自由文本 PII 正则脱敏纯函数（ADR 0010 / ADR 0014 §7.2 / #121 / #122）。

不注册为 AI 工具：外发防泄露过滤器由 AI 网关强制执行，严禁开放给 AI 智能体调用或绕过。
"""

import json
from collections.abc import Mapping, Sequence
from dataclasses import replace
from types import MappingProxyType
from typing import Any, Final

from pydantic import BaseModel
from pydantic_ai.messages import (
    InstructionDeltaPart,
    ModelMessage,
    ModelRequest,
    ModelRequestPart,
    ModelResponse,
    ModelResponsePart,
    ModelSettingsDeltaPart,
    NativeToolCallPart,
    NativeToolReturnPart,
    RetryFeedbackPart,
    SystemPromptPart,
    TextPart,
    ThinkingPart,
    ToolAvailabilityDeltaPart,
    ToolCallPart,
    ToolReturnPart,
    UserContent,
    UserPromptPart,
)

from app.core.redaction import REDACTED_VALUE, is_sensitive_key, normalize_sensitive_key, passes_luhn, redact_text
from app.db.ai_enums import AiScene

# 任何场景都严禁外发的硬红线字段名（无论嵌套层级）
FORBIDDEN_EGRESS_KEYS: Final[frozenset[str]] = frozenset(
    {
        "phone",
        "mobile",
        "phone_level",
        "employee_phone",
        "employee_phone_level",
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
        "employee_name",
        "username",
        "login",
        "employee_id",
        "account_id",
    }
)

# assessment_extract 额外严禁外发的员工个人数据与行级业务记录字段（绝不外发员工明细或 PII）
_ASSESSMENT_EXTRACT_FORBIDDEN_KEYS: Final[frozenset[str]] = frozenset(
    {
        "employees",
        "employee_rows",
        "records",
        "rows",
        "employee_no",
        "employee_name",
        "display_name",
        "username",
        "login",
        "employee_id",
        "account_id",
        "salary",
        "bonus",
    }
)

# 考核类只读助手工具纵深防线：无论出参如何构造，绝不向外部模型外发员工工号、姓名、账号或手机号
_ASSESSMENT_TOOL_FORBIDDEN_KEYS: Final[frozenset[str]] = frozenset(
    {
        "employee_id",
        "employee_no",
        "employee_name",
        "display_name",
        "username",
        "login",
        "account_id",
        "phone",
        "employee_phone",
        "employee_phone_level",
    }
)

TOOL_FORBIDDEN_EGRESS_KEYS: Final[Mapping[str, frozenset[str]]] = MappingProxyType(
    {
        "assessment_results_summary": _ASSESSMENT_TOOL_FORBIDDEN_KEYS
        | frozenset({"employee_label", "rank", "department_rank", "total_score", "top_samples", "bottom_samples"}),
        "assessment_indicator_explain": _ASSESSMENT_TOOL_FORBIDDEN_KEYS,
    }
)

# 页面级外发纵深防线：考核结果列表筛选严禁将历史 keyword（员工姓名/工号）外发至外部模型
PAGE_FORBIDDEN_EGRESS_KEYS: Final[Mapping[str, frozenset[str]]] = MappingProxyType(
    {
        "assessments.results": frozenset({"keyword"}) | _ASSESSMENT_TOOL_FORBIDDEN_KEYS,
    }
)

# ADR 0014 §7.2 及 v2 考核方案提取可外发字段白名单（未登记字段一律删除）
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
                "available_schemes",
                "scheme_id",
                "scheme_code",
                "available_months",
                "assessment_month",
                "current_filter",
                "keyword",
                "include_descendants",
                "member_status",
                "min_score",
                "max_score",
                "sort",
                "sort_by",
                "sort_order",
            }
        ),
        AiScene.RECORD_SUMMARY: frozenset(
            {
                "page_key",
                "record_count",
                "total",
                "records",
                "record",
                "employee_label",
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
                # 考核单条结果匿名摘要白名单（不含 employee_no / employee_name / phone）
                "scheme_code",
                "scheme_name",
                "assessment_month",
                "is_current_batch",
                "total_score",
                "rank",
                "department_rank",
                "formula_version_no",
                "formula_effective_month",
                "metrics",
                "metric_code",
                "metric_name",
                "achievement_rate",
                "unclamped_score",
                "final_metric_score",
                "weight",
                "weighted_score",
                "raw_inputs",
                "label",
                "value",
                "calculation_steps",
                "step_no",
                "op_label",
                "output_value",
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
                # v2 考核只读助手工具出参白名单（匿名口径，工具级黑名单另行剥离工号/姓名）
                "scheme_code",
                "scheme_name",
                "assessment_month",
                "department_name",
                "department_filter",
                "formula_version_no",
                "formula_effective_month",
                "participant_count",
                "average_score",
                "median_score",
                "min_score",
                "max_score",
                "score_bands",
                "band_label",
                "count",
                "ratio",
                "department_averages",
                "metric_averages",
                "suppressed",
                "protected_sections",
                "employee_label",
                "total_score",
                "rank",
                "department_rank",
                "metric_code",
                "metric_name",
                "weight",
                "precision_scale",
                "normalize_weights",
                "input_columns",
                "column_name",
                "label",
                "required",
                "source_excerpt",
                "steps",
                "step_no",
                "op",
                "op_label",
                "description",
                "total_score_rule",
            }
        ),
        AiScene.ASSESSMENT_EXTRACT: frozenset(
            {
                # 考核方案元信息与脱敏后的方案正文
                "scheme_code",
                "scheme_name",
                "effective_month",
                "version_no",
                "document_text",
                "document_extension",
                # 白名单业务数据源表与列结构元数据（绝不含任何员工明细行）
                "data_source_tables",
                "table_name",
                "columns",
                "column_name",
                "data_type",
                "udt_name",
                "is_nullable",
                # 上月已发布公式结构摘要（便于保持指标编码连续性）
                "previous_formula",
                "formula_code",
                "precision_scale",
                "rounding_mode",
                "inputs",
                "label",
                "required",
                "allow_null",
                "min_value",
                "max_value",
                "source_table",
                "source_column",
                "validation",
                "key_column",
                "department_column",
                "max_headcount_drift_ratio",
                "metric_sum_drift_thresholds",
                "metrics",
                "code",
                "name",
                "weight",
                "input_columns",
                "steps",
                "op",
                "numerator_column",
                "denominator_column",
                "zero_denominator_fallback",
                "actual_column",
                "target_column",
                "direction",
                "zero_target_fallback",
                "zero_actual_lower_is_better_fallback",
                "mode",
                "bands",
                "include_min",
                "include_max",
                "score",
                "end_score",
                "default_score",
                "min_score",
                "max_score",
                "column",
                "operation",
                "null_fill",
                "operator_name",
                "params",
                "source_excerpt",
                "total_score",
                "normalize_weights",
                "min_total_score",
                "max_total_score",
                "rank_method",
                "tie_breaker_columns",
            }
        ),
    }
)


def scrub_pii_text(text: str) -> str:
    """委托 app.core.redaction.redact_text 执行统一 PII 与凭据脱敏（全仓唯一正则来源）。"""
    return redact_text(text)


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
    extra_forbidden_keys: frozenset[str] | None = None,
) -> dict[str, Any]:
    """按场景白名单投影结构化载荷并脱敏所有字符串（未登记字段一律剔除）。"""
    allowed = EGRESS_WHITELIST[scene]
    if extra_allowed_keys is not None:
        # 与工具出参白名单取交集，确保双层白名单同时生效
        allowed = allowed & extra_allowed_keys
    forbidden = FORBIDDEN_EGRESS_KEYS
    if scene is AiScene.RECORD_SUMMARY:
        forbidden = forbidden | _SUMMARY_FORBIDDEN_KEYS
    elif scene is AiScene.ASSESSMENT_EXTRACT:
        forbidden = forbidden | _ASSESSMENT_EXTRACT_FORBIDDEN_KEYS
    if extra_forbidden_keys:
        forbidden = forbidden | extra_forbidden_keys
    raw = payload.model_dump(mode="json") if isinstance(payload, BaseModel) else dict(payload)
    page_key = raw.get("page_key")
    if scene is AiScene.RECORD_SUMMARY and page_key == "assessments.result":
        return {"suppressed": True}
    if isinstance(page_key, str) and page_key in PAGE_FORBIDDEN_EGRESS_KEYS:
        forbidden = forbidden | PAGE_FORBIDDEN_EGRESS_KEYS[page_key]
    result = _project_value(raw, allowed_keys=allowed, forbidden_keys=forbidden)
    assert isinstance(result, dict)
    return result


def _scrub_tool_return_content(
    scene: AiScene,
    content: object,
    *,
    tool_name: str | None = None,
) -> object:
    tool_forbidden = TOOL_FORBIDDEN_EGRESS_KEYS.get(tool_name or "", frozenset())
    if isinstance(content, BaseModel):
        return project_for_egress(scene, content, extra_forbidden_keys=tool_forbidden)
    if isinstance(content, Mapping):
        return project_for_egress(scene, content, extra_forbidden_keys=tool_forbidden)
    if isinstance(content, list):
        allowed = EGRESS_WHITELIST[scene]
        extra_forbidden = (
            _SUMMARY_FORBIDDEN_KEYS
            if scene is AiScene.RECORD_SUMMARY
            else (_ASSESSMENT_EXTRACT_FORBIDDEN_KEYS if scene is AiScene.ASSESSMENT_EXTRACT else frozenset())
        )
        forbidden = FORBIDDEN_EGRESS_KEYS | extra_forbidden | tool_forbidden
        return _project_value(content, allowed_keys=allowed, forbidden_keys=forbidden)
    if isinstance(content, str):
        stripped = content.strip()
        if stripped.startswith(("{", "[")):
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                return scrub_pii_text(content)
            if isinstance(parsed, Mapping):
                return json.dumps(
                    project_for_egress(scene, parsed, extra_forbidden_keys=tool_forbidden),
                    ensure_ascii=False,
                )
            if isinstance(parsed, list):
                allowed = EGRESS_WHITELIST[scene]
                extra_forbidden = (
                    _SUMMARY_FORBIDDEN_KEYS
                    if scene is AiScene.RECORD_SUMMARY
                    else (_ASSESSMENT_EXTRACT_FORBIDDEN_KEYS if scene is AiScene.ASSESSMENT_EXTRACT else frozenset())
                )
                forbidden = FORBIDDEN_EGRESS_KEYS | extra_forbidden | tool_forbidden
                return json.dumps(
                    _project_value(parsed, allowed_keys=allowed, forbidden_keys=forbidden),
                    ensure_ascii=False,
                )
        return scrub_pii_text(content)
    return content


def _scrub_user_content(scene: AiScene, content: str | Sequence[UserContent]) -> str | Sequence[UserContent]:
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
        scrubbed_items: list[str] = []
        for item in content:
            if not isinstance(item, str):
                raise ValueError(f"AI 外发网关拒绝非纯文本用户消息部件：{type(item).__qualname__}")
            scrubbed_items.append(scrub_pii_text(item))
        return scrubbed_items
    raise ValueError(f"AI 外发网关拒绝非纯文本用户消息载荷：{type(content).__qualname__}")


def _is_forbidden_or_sensitive_key(key: str) -> bool:
    return normalize_sensitive_key(key) in FORBIDDEN_EGRESS_KEYS or is_sensitive_key(key)


def _scrub_freeform_structure(value: object, *, _depth: int = 0) -> object:
    """递归脱敏历史部件中的自由结构（不丢弃工具入参/错误明细骨架，但彻底脱敏敏感键取值与所有字符串中的 PII/凭据）。"""
    if _depth > 16:
        return REDACTED_VALUE
    if isinstance(value, BaseModel):
        value = value.model_dump(mode="json")
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.startswith(("{", "[")):
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                return scrub_pii_text(value)
            if isinstance(parsed, (Mapping, list)):
                return json.dumps(_scrub_freeform_structure(parsed, _depth=_depth + 1), ensure_ascii=False)
        return scrub_pii_text(value)
    if isinstance(value, Mapping):
        raw_loc = value.get("loc")
        loc_has_sensitive_key = (
            isinstance(raw_loc, Sequence)
            and not isinstance(raw_loc, (str, bytes, bytearray))
            and any(isinstance(seg, str) and _is_forbidden_or_sensitive_key(seg) for seg in raw_loc)
        )
        scrubbed_map: dict[str, Any] = {}
        for raw_k, raw_v in value.items():
            key_str = str(raw_k)
            if _is_forbidden_or_sensitive_key(key_str) or (key_str == "input" and loc_has_sensitive_key):
                scrubbed_map[key_str] = REDACTED_VALUE
            elif key_str == "loc" and isinstance(raw_v, tuple):
                scrubbed_map[key_str] = tuple(scrub_pii_text(seg) if isinstance(seg, str) else seg for seg in raw_v)
            else:
                scrubbed_map[key_str] = _scrub_freeform_structure(raw_v, _depth=_depth + 1)
        return scrubbed_map
    if isinstance(value, tuple):
        return tuple(_scrub_freeform_structure(item, _depth=_depth + 1) for item in value)
    if isinstance(value, list):
        return [_scrub_freeform_structure(item, _depth=_depth + 1) for item in value]
    return value


def _scrub_retry_content(content: object) -> object:
    if isinstance(content, str):
        return scrub_pii_text(content)
    return _scrub_freeform_structure(content)


def _scrub_tool_call_args(args: str | dict[str, Any] | None) -> str | dict[str, Any] | None:
    if args is None:
        return None
    if isinstance(args, str):
        stripped = args.strip()
        if stripped.startswith(("{", "[")):
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                return scrub_pii_text(args)
            if isinstance(parsed, (Mapping, list)):
                return json.dumps(_scrub_freeform_structure(parsed), ensure_ascii=False)
        return scrub_pii_text(args)
    if isinstance(args, Mapping):
        scrubbed = _scrub_freeform_structure(args)
        assert isinstance(scrubbed, dict)
        return scrubbed
    return args


class UnsupportedEgressPartError(ValueError):
    """外发网关遇到未登记的消息部件：直接拒绝外发（fail-closed），新增部件类型须先登记脱敏规则。"""

    def __init__(self, part: object) -> None:
        super().__init__(f"AI 外发网关拒绝未登记的消息部件：{type(part).__module__}.{type(part).__qualname__}")


# 外发白名单按“精确类型”登记：子类（如工具检索、能力加载的回执部件）可能携带额外字段，必须单独登记脱敏规则
ALLOWED_EGRESS_REQUEST_PARTS: Final[frozenset[type]] = frozenset(
    {
        UserPromptPart,
        SystemPromptPart,
        ToolReturnPart,
        RetryFeedbackPart,
        InstructionDeltaPart,
        ModelSettingsDeltaPart,  # 仅模型参数，无自由文本，原样外发
        ToolAvailabilityDeltaPart,  # 仅工具名，无自由文本，原样外发
    }
)
ALLOWED_EGRESS_RESPONSE_PARTS: Final[frozenset[type]] = frozenset(
    {TextPart, ThinkingPart, ToolCallPart, NativeToolCallPart, NativeToolReturnPart}
)


def _scrub_request_part(scene: AiScene, part: ModelRequestPart) -> ModelRequestPart:
    if type(part) not in ALLOWED_EGRESS_REQUEST_PARTS:
        raise UnsupportedEgressPartError(part)
    if isinstance(part, UserPromptPart):
        return replace(part, content=_scrub_user_content(scene, part.content))
    if isinstance(part, SystemPromptPart):
        scrubbed_meta = (
            _scrub_freeform_structure(part.metadata) if isinstance(part.metadata, Mapping) else part.metadata
        )
        assert scrubbed_meta is None or isinstance(scrubbed_meta, dict)
        return replace(part, content=scrub_pii_text(part.content), metadata=scrubbed_meta)
    if isinstance(part, ToolReturnPart):
        if part.outcome != "success":
            return replace(part, content=_scrub_retry_content(part.content))
        return replace(part, content=_scrub_tool_return_content(scene, part.content, tool_name=part.tool_name))
    if isinstance(part, RetryFeedbackPart):
        scrubbed_retry: Any = _scrub_retry_content(part.content)
        return replace(part, content=scrubbed_retry)
    if isinstance(part, InstructionDeltaPart):
        return replace(part, content=scrub_pii_text(part.content) if part.content is not None else None)
    return part


def _scrub_response_part(part: ModelResponsePart) -> ModelResponsePart:
    if type(part) not in ALLOWED_EGRESS_RESPONSE_PARTS:
        raise UnsupportedEgressPartError(part)
    if isinstance(part, TextPart | ThinkingPart):
        return replace(part, content=scrub_pii_text(part.content))
    if isinstance(part, ToolCallPart | NativeToolCallPart):
        return replace(part, args=_scrub_tool_call_args(part.args))
    if isinstance(part, NativeToolReturnPart):
        scrubbed_native: Any = _scrub_retry_content(part.content)
        return replace(part, content=scrubbed_native)
    raise UnsupportedEgressPartError(part)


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
            raise UnsupportedEgressPartError(msg)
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
    "PAGE_FORBIDDEN_EGRESS_KEYS",
    "TOOL_FORBIDDEN_EGRESS_KEYS",
    "count_message_chars",
    "filter_for_egress",
    "passes_luhn",
    "project_for_egress",
    "scrub_pii_text",
]
