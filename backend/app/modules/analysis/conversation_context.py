"""Q2-07 (#382) 会话级结构化多轮分析上下文、澄清续接、增量迭代与实时一致性失效守卫。

不注册为 AI 工具，不依赖 AI ORM 表（严格遵守 R2/R7 分层边界）：
- 仅持久化与传递受控结构化元数据（来源键、字段标识、算子、图表类型、待澄清缺口与引用代号）；
- 严禁存储原始业务行数据、未脱敏个人信息或历史汇总数值快照；
- 上下文载荷在落库前经租户 SecretBox AES-256-GCM + (tenant, conversation, account, employee) AAD 认证加密；
- 下一轮续跑前强制实时核验画布归属、正式版本、草稿结构、数据源版本、权限策略版本与每个已绑定字段的可见性。
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Final, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.ai.analysis import (
    Catalog,
    ClarificationPrompt,
    NlFilterHint,
    NlJoinHint,
    NlOrgMatchHint,
    NlPlanHints,
    detect_injection_or_unauthorized_code,
)
from app.ai.protocol import AnalysisContextSummary
from app.core.errors import AppError, ErrorCode
from app.core.secret_box import SecretBox, build_secret_aad
from app.engine.analytics.plan import Plan
from app.modules.analysis.nl_planner import (
    _DISJUNCTION_RE,
    _NEGATE_OP,
    _OP_TOKENS,
    _ORG_NAME_MATCH_RE,
    _PERSON_FILTER_OR_BYPASS_RE,
    _PII_LITERAL_RE,
    _REGION_VALUE_HINT_RE,
    _STRIP_WRAP,
    AggOp,
    ChartKind,
    FilterOp,
    _ambiguous_clarification,
    _filters_pairwise_disjoint,
    _format_available_hint,
    _is_time_binding,
    _known_field_token_patterns,
    _match_field_in_bindings,
    _normalize_nl_text,
    _primary_bindings,
    _resolve_unique_binding,
    _split_multi_field_tokens,
    _unresolved_clarification,
    _validate_literal_value,
    analyze_nl_proposal_question,
)
from app.modules.analysis.proposal import ColumnBinding, Vocabulary, candidate_digest, fingerprint
from app.modules.analysis.schemas import FieldBindingItem, ProposalBase

type ContextIntentKind = Literal[
    "nl_proposal",
    "field_summary",
    "field_bar",
    "summary",
    "bar",
    "join",
    "union",
    "lookup",
]
type ClarificationIntentKind = Literal[
    "coverage_ratio",
    "general_ratio",
    "nl_proposal",
    "field_proposal",
    "join_combine",
]

_COVERED_STORE_MEASURE_NAMES: Final[frozenset[str]] = frozenset(
    {
        "covered_stores",
        "actual_stores",
        "visited_stores",
        "active_stores",
        "reached_stores",
        "覆盖门店数",
        "已覆盖门店数",
        "实际门店数",
        "拜访门店数",
        "已拜访门店数",
    }
)
_READONLY_QUESTION_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:(?:当前|这个|这张)?画布(?:的)?(?:结构|流程|节点关系|有什么|做了什么|是怎么连接的|有哪些节点)?"
    r"|(?:当前|这个)?(?:数据集)?(?:有|包含)?(?:哪些|什么)?(?:可用|可用的|授权的)?(?:数据集|字段|列|维度|度量)(?:有哪些|有什么)?"
    r"|(?:支持|可以使用|有)?(?:哪些|什么)?节点(?:类型)?(?:有哪些|有什么)?"
    r"|(?:本次|当前|这个)?(?:节点|分组汇总|汇总|运行|执行|分析)?(?:结果|数据|人数|去重人数|计数)(?:是多少|是什么|如何|有多少|怎么样)?)$"
)
_COMPARE_BRANCH_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:把|将|再把|再将|给|再给|增加|追加|再加|加上|补一条|加一条|加一个|添加)\s*"
    r"(?P<target>[^，,。；;]+?)\s*"
    r"(?:加一条|加一个|作为|做一条|做一个|设为|做成)?\s*对比分支"
    r"|(?:增加|追加|再加|加上|添加|补一条)\s*(?P<target2>[^，,。；;]+?)\s*(?:的)?(?:对比分支|分支对比|做对比|对比)"
)
_FOLLOWUP_CUE_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:再|还|另外|并且|顺便|同时|然后|接着|在此基础上|继续|改成|改为|换成|改用|换用|改看|加上|再加|增加|追加|补上|补充|补一条|取消|删掉)"
    r"|对比分支|分母(?:用|为|是|选|按|=|:|：)|分子(?:用|为|是|选|按|=|:|：)"
    r"|^(?:改为|改成|换成|改用|画|绘制|展示为)?(?:柱状图|条形图|折线图|曲线图|饼图|表格展示)$"
    r"|^(?:按(?:第一个)?(?:汇总值|结果|指标))?(?:改为|改成)?(?:降序|升序|从高到低|从大到小|从低到高|从小到大)(?:排序|排列)?$"
)
_DENOM_RE: Final[re.Pattern[str]] = re.compile(
    r"分母\s*(?:用|为|是|选|按|=|:|：)?\s*(?P<agg_pre>平均|均值|合计|总和|求和)?"
    r"\s*(?P<col>[\[【「`\"']?[A-Za-z_][A-Za-z0-9_]*[\]】」`\"']?|[\[【「`\"']?[\u4e00-\u9fff]{1,12}[\]】」`\"']?)"
    r"\s*(?P<agg_post>均值|平均值|平均|合计|总和|求和)?"
)
_NUMER_RE: Final[re.Pattern[str]] = re.compile(
    r"分子\s*(?:用|为|是|选|按|=|:|：)?\s*(?P<agg_pre>平均|均值|合计|总和|求和|计数|数量)?"
    r"\s*(?P<col>[\[【「`\"']?[A-Za-z_][A-Za-z0-9_]*[\]】」`\"']?|[\[【「`\"']?[\u4e00-\u9fff]{1,12}[\]】」`\"']?)"
    r"\s*(?P<agg_post>均值|平均值|平均|合计|总和|求和|计数|数量)?"
)
_AGG_LABELS: Final[Mapping[str, str]] = {
    "distinct_person": "去重人数",
    "count": "记录计数",
    "sum": "合计",
    "avg": "平均值",
}
_CHART_LABELS: Final[Mapping[str, str]] = {
    "bar": "柱状图",
    "line": "折线图",
    "pie": "饼图",
    "table": "表格",
}


class ContextFieldRef(BaseModel):
    """已确认的受控字段引用（绑定稳定来源键与字段 ID，供跨轮权限与可见性实时重验）。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    field_key: str
    source_key: str
    dataset_id: UUID | None = None
    source_node_id: str | None = None
    field_id: str
    column: str
    label: str
    role: Literal["dimension", "measure"]


class ContextFilterState(BaseModel):
    """单条受控筛选条件（仅在服务端加密存储于会话上下文密文中，绝不落明文业务行或历史数值）。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    field: ContextFieldRef
    op: FilterOp
    value: str | int | float | bool | None = None
    parameter: str | None = None


class PendingClarificationState(BaseModel):
    """待澄清缺口上下文（供下一轮自然回复补全缺失分母、维度或关联键）。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    reason_code: str
    missing_items: tuple[str, ...] = ()
    intent_kind: ClarificationIntentKind = "nl_proposal"
    ratio_metric_label: str | None = None
    partial_filters: tuple[ContextFilterState, ...] = ()
    partial_filter_combine: Literal["and", "union"] = "and"
    partial_dedup_keys: tuple[ContextFieldRef, ...] = ()
    partial_dedup_order_by: ContextFieldRef | None = None
    partial_dedup_descending: bool = False
    partial_dedup_before_filter: bool = False
    partial_group_by: tuple[ContextFieldRef, ...] = ()
    partial_agg_op: AggOp | None = None
    partial_measure: ContextFieldRef | None = None
    partial_second_agg_op: Literal["count", "sum", "avg"] | None = None
    partial_second_measure: ContextFieldRef | None = None
    partial_chart_type: ChartKind | None = None
    partial_sort_descending: bool | None = None
    partial_wants_split: bool = False
    partial_wants_output: bool = False


class ActiveAnalysisSpec(BaseModel):
    """最近一轮已确认/已生成提案的受控结构化分析口径。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    intent: ContextIntentKind = "nl_proposal"
    filters: tuple[ContextFilterState, ...] = ()
    filter_combine: Literal["and", "union"] = "and"
    wants_split: bool = False
    dedup_keys: tuple[ContextFieldRef, ...] = ()
    dedup_order_by: ContextFieldRef | None = None
    dedup_descending: bool = False
    dedup_before_filter: bool = False
    org_match_mode: Literal["staff_code", "department"] | None = None
    org_match_left_key: ContextFieldRef | None = None
    org_match_department_by: Literal["id", "code", "name"] = "id"
    org_match_include_dept: bool = False
    org_match_include_status: bool = False
    join_left_key: ContextFieldRef | None = None
    join_right_key: ContextFieldRef | None = None
    join_how: Literal["inner", "left", "right", "full"] | None = None
    group_by: tuple[ContextFieldRef, ...] = ()
    agg_op: AggOp | None = None
    measure: ContextFieldRef | None = None
    second_agg_op: Literal["count", "sum", "avg"] | None = None
    second_measure: ContextFieldRef | None = None
    wants_ratio: bool = False
    sort_descending: bool | None = None
    sort_field: ContextFieldRef | None = None
    sort_by_metric: bool = False
    chart_type: ChartKind | None = None
    wants_output: bool = False


class LastPlanSummary(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    plan_id: UUID
    state: Literal["pending", "confirmed", "cancelled", "expired", "superseded"]
    step_labels: tuple[str, ...] = ()


class LastProposalSummary(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    proposal_id: UUID
    base_version: int | None = None
    candidate_digest: str | None = None
    referenced_node_codes: tuple[str, ...] = ()
    bound_fields: tuple[ContextFieldRef, ...] = ()


class AnalysisConversationContextPayload(BaseModel):
    """会话级结构化多轮分析上下文（extra=forbid，严禁业务行数据、PII 或历史汇总数值）。"""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1] = 1
    active_spec: ActiveAnalysisSpec | None = None
    pending_clarification: PendingClarificationState | None = None
    last_plan: LastPlanSummary | None = None
    last_proposal: LastProposalSummary | None = None
    bound_sources: dict[str, int] = Field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ContextValidationResult:
    status: Literal["valid", "revoked_field", "baseline_drifted"]
    detail: str = ""


@dataclass(frozen=True, slots=True)
class MultiTurnFollowupResolution:
    handled: bool
    hints: NlPlanHints | None = None
    value_literals: dict[str, str | int | float | bool] = field(default_factory=dict)
    clarification: ClarificationPrompt | None = None
    updated_pending_clarification: PendingClarificationState | None = None
    inherited: bool = False


def conversation_context_aad(
    *,
    tenant_id: UUID,
    conversation_id: UUID,
    account_id: UUID,
    employee_id: UUID,
) -> bytes:
    return build_secret_aad(
        scope="tenant",
        key=f"analysis_conversation_context:{conversation_id}:{account_id}:{employee_id}",
        tenant_id=tenant_id,
    )


def encrypt_conversation_context(
    secret_box: SecretBox,
    payload: AnalysisConversationContextPayload,
    *,
    tenant_id: UUID,
    conversation_id: UUID,
    account_id: UUID,
    employee_id: UUID,
) -> bytes:
    raw = json.dumps(payload.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return secret_box.encrypt(
        raw,
        aad=conversation_context_aad(
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            account_id=account_id,
            employee_id=employee_id,
        ),
    )


def decrypt_conversation_context(
    secret_box: SecretBox,
    ciphertext: bytes,
    *,
    tenant_id: UUID,
    conversation_id: UUID,
    account_id: UUID,
    employee_id: UUID,
) -> AnalysisConversationContextPayload:
    raw = secret_box.decrypt(
        ciphertext,
        aad=conversation_context_aad(
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            account_id=account_id,
            employee_id=employee_id,
        ),
    )
    return AnalysisConversationContextPayload.model_validate_json(raw)


def _source_key_of(binding: ColumnBinding) -> str:
    if binding.dataset_id is not None:
        return f"dataset:{binding.dataset_id}"
    return f"excel:{binding.source_node_id or 'local'}"


def _binding_to_ref(binding: ColumnBinding) -> ContextFieldRef:
    src_key = _source_key_of(binding)
    return ContextFieldRef(
        field_key=f"{src_key}:{binding.field_id}",
        source_key=src_key,
        dataset_id=binding.dataset_id,
        source_node_id=binding.source_node_id,
        field_id=binding.field_id,
        column=binding.column,
        label=binding.label,
        role=binding.role,
    )


def _ref_from_code(code: str, vocabulary: Vocabulary) -> ContextFieldRef | None:
    binding = vocabulary.bindings.get(code)
    if binding is None:
        return None
    return _binding_to_ref(binding)


def _remap_field_ref(
    ref: ContextFieldRef,
    vocabulary: Vocabulary,
    *,
    prefer_short: bool = True,
) -> ColumnBinding | None:
    """将持久化字段引用严格重映射到当前可见词表（来源键、字段 ID 与角色必须完全匹配）。"""
    for binding in vocabulary.bindings.values():
        if _source_key_of(binding) != ref.source_key:
            continue
        if binding.field_id != ref.field_id or binding.role != ref.role:
            continue
        if prefer_short and binding.short_code is not None:
            return binding
    for binding in vocabulary.bindings.values():
        if _source_key_of(binding) == ref.source_key and binding.field_id == ref.field_id and binding.role == ref.role:
            return binding
    return None


def _code_for_binding(binding: ColumnBinding) -> str:
    return binding.short_code or binding.code


def build_active_spec_from_hints(
    *,
    intent: str,
    nl_hints: NlPlanHints | None,
    value_literals: Mapping[str, str | int | float | bool],
    vocabulary: Vocabulary,
    target_group_ref: str | None = None,
    target_measure_ref: str | None = None,
    target_operation: AggOp | None = None,
) -> ActiveAnalysisSpec | None:
    """将本轮已绑定的受控规划转为稳定字段标识的上下文规格（剥离临时 F/V 代号依赖）。"""
    if intent == "nl_proposal" and nl_hints is not None:
        filters: list[ContextFilterState] = []
        for flt in nl_hints.filters:
            fref = _ref_from_code(flt.column, vocabulary)
            if fref is None:
                continue
            val = value_literals.get(flt.value_code) if flt.value_code is not None else None
            param_name = vocabulary.parameters.get(flt.parameter) if flt.parameter is not None else None
            filters.append(ContextFilterState(field=fref, op=flt.op, value=val, parameter=param_name))
        dedup_keys = tuple(r for k in nl_hints.dedup_keys if (r := _ref_from_code(k, vocabulary)) is not None)
        dedup_order = _ref_from_code(nl_hints.dedup_order_by, vocabulary) if nl_hints.dedup_order_by else None
        org_left = _ref_from_code(nl_hints.org_match.left_key, vocabulary) if nl_hints.org_match else None
        join_left = _ref_from_code(nl_hints.join.left_key, vocabulary) if nl_hints.join else None
        join_right = _ref_from_code(nl_hints.join.right_key, vocabulary) if nl_hints.join else None
        group_by = tuple(r for g in nl_hints.group_by if (r := _ref_from_code(g, vocabulary)) is not None)
        measure = _ref_from_code(nl_hints.measure, vocabulary) if nl_hints.measure else None
        second_measure = _ref_from_code(nl_hints.second_measure, vocabulary) if nl_hints.second_measure else None
        sort_by_metric = bool(nl_hints.sort_column and nl_hints.sort_column.startswith("M"))
        sort_field = (
            _ref_from_code(nl_hints.sort_column, vocabulary) if nl_hints.sort_column and not sort_by_metric else None
        )
        return ActiveAnalysisSpec(
            intent="nl_proposal",
            filters=tuple(filters),
            filter_combine=nl_hints.filter_combine,
            wants_split=nl_hints.wants_split,
            dedup_keys=dedup_keys,
            dedup_order_by=dedup_order,
            dedup_descending=nl_hints.dedup_descending,
            dedup_before_filter=nl_hints.dedup_before_filter,
            org_match_mode=nl_hints.org_match.mode if nl_hints.org_match else None,
            org_match_left_key=org_left,
            org_match_department_by=nl_hints.org_match.department_match_by if nl_hints.org_match else "id",
            org_match_include_dept=nl_hints.org_match.include_primary_department if nl_hints.org_match else False,
            org_match_include_status=nl_hints.org_match.include_status if nl_hints.org_match else False,
            join_left_key=join_left,
            join_right_key=join_right,
            join_how=nl_hints.join.how if nl_hints.join else None,
            group_by=group_by,
            agg_op=nl_hints.agg_op,
            measure=measure,
            second_agg_op=nl_hints.second_agg_op,
            second_measure=second_measure,
            wants_ratio=nl_hints.wants_ratio,
            sort_descending=nl_hints.sort_descending,
            sort_field=sort_field,
            sort_by_metric=sort_by_metric,
            chart_type=nl_hints.chart_type,
            wants_output=nl_hints.wants_output,
        )

    if intent in {"field_summary", "field_bar"} and target_group_ref is not None and target_operation is not None:
        gref = _ref_from_code(target_group_ref, vocabulary)
        if gref is None:
            return None
        mref = _ref_from_code(target_measure_ref, vocabulary) if target_measure_ref else None
        return ActiveAnalysisSpec(
            intent=intent,
            group_by=(gref,),
            agg_op=target_operation,
            measure=mref,
            chart_type="bar" if intent == "field_bar" else None,
        )
    return None


def build_pending_clarification_state(
    *,
    question: str,
    reason_code: str,
    missing_items: tuple[str, ...] | list[str],
    vocabulary: Vocabulary | None,
) -> PendingClarificationState:
    """从触发澄清的问题提取受控缺口与已可安全绑定的部分口径（零原文行/零 PII）。"""
    text = _normalize_nl_text(question)
    intent_kind: ClarificationIntentKind = "nl_proposal"
    ratio_metric_label: str | None = None
    if reason_code == "missing_denominator":
        if "门店" in text and "覆盖率" in text:
            intent_kind = "coverage_ratio"
            ratio_metric_label = "门店覆盖率"
        else:
            intent_kind = "general_ratio"
            m = re.search(r"([\u4e00-\u9fff]{0,6}(?:覆盖率|渗透率|达成率|完成率|转化率|市占率|占有率))", text)
            ratio_metric_label = m.group(1) if m else "比率指标"
    elif reason_code == "missing_join_key":
        intent_kind = "join_combine"

    partial_filters: list[ContextFilterState] = []
    partial_group_by: list[ContextFieldRef] = []
    partial_agg_op: AggOp | None = None
    partial_measure: ContextFieldRef | None = None
    partial_chart: ChartKind | None = None
    partial_sort_desc: bool | None = None

    if vocabulary is not None and not vocabulary.protected and not vocabulary.primary_protected:
        bindings = _primary_bindings(vocabulary)
        # 仅提取可安全、无歧义解析的部分线索，绝不猜测或吞掉非法输入
        if re.search(r"柱状图|条形图", text):
            partial_chart = "bar"
        elif re.search(r"折线图|曲线图", text):
            partial_chart = "line"
        elif re.search(r"饼图", text):
            partial_chart = "pie"
        if re.search(r"降序|从高到低|从大到小", text):
            partial_sort_desc = True
        elif re.search(r"升序|从低到高|从小到大", text):
            partial_sort_desc = False

        if reason_code == "missing_dimension":
            if re.search(r"平均值|平均|均值|均价", text):
                partial_agg_op = "avg"
            elif re.search(r"总和|合计|求和|总额|总计", text):
                partial_agg_op = "sum"
            elif re.search(r"数量|计数|条数|笔数|记录数", text):
                partial_agg_op = "count"
            if partial_agg_op in {"avg", "sum"}:
                measure_bindings = [b for b in bindings if b.role == "measure"]
                matched_m: list[ColumnBinding] = []
                seen_m: set[str] = set()
                for tok, b in _known_field_token_patterns(measure_bindings):
                    is_ascii = bool(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", tok))
                    pat = rf"(?<![A-Za-z0-9_]){re.escape(tok)}(?![A-Za-z0-9_])" if is_ascii else re.escape(tok)
                    if re.search(pat, text, re.IGNORECASE if is_ascii else 0) and b.column not in seen_m:
                        matched_m.append(b)
                        seen_m.add(b.column)
                if len(matched_m) == 1:
                    partial_measure = _binding_to_ref(matched_m[0])

        # 尝试提取「只看华东区计算门店覆盖率」中的唯一可确认区域/前缀筛选
        simple_only = re.search(
            r"(?P<prefix>只看|仅看|限定|只要|排除|去掉|剔除)\s*(?P<val>[^，,。；;、\s]+?)"
            r"(?=(?:的|计算|统计|汇总|按|门店|覆盖率|渗透率|达成率|，|,|。|$))",
            text,
        )
        if simple_only:
            raw_val = simple_only.group("val").translate(_STRIP_WRAP).strip()
            if raw_val and not _PII_LITERAL_RE.search(raw_val):
                op_kind: FilterOp = "ne" if simple_only.group("prefix") in {"排除", "去掉", "剔除"} else "eq"
                dim_bindings = [b for b in bindings if b.role == "dimension"]
                if _REGION_VALUE_HINT_RE.fullmatch(raw_val):
                    reg_matches = _match_field_in_bindings("区域", dim_bindings, role="dimension")
                    if len(reg_matches) == 1:
                        partial_filters.append(
                            ContextFilterState(field=_binding_to_ref(reg_matches[0]), op=op_kind, value=raw_val)
                        )

    return PendingClarificationState(
        reason_code=reason_code,
        missing_items=tuple(missing_items),
        intent_kind=intent_kind,
        ratio_metric_label=ratio_metric_label,
        partial_filters=tuple(partial_filters),
        partial_group_by=tuple(partial_group_by),
        partial_agg_op=partial_agg_op,
        partial_measure=partial_measure,
        partial_chart_type=partial_chart,
        partial_sort_descending=partial_sort_desc,
    )


def collect_referenced_fields(payload: AnalysisConversationContextPayload) -> list[ContextFieldRef]:
    refs: list[ContextFieldRef] = []
    seen: set[str] = set()

    def _add(ref: ContextFieldRef | None) -> None:
        if ref is None:
            return
        dedup = f"{ref.field_key}:{ref.role}"
        if dedup not in seen:
            seen.add(dedup)
            refs.append(ref)

    if payload.active_spec is not None:
        s = payload.active_spec
        for flt in s.filters:
            _add(flt.field)
        for k in s.dedup_keys:
            _add(k)
        _add(s.dedup_order_by)
        _add(s.org_match_left_key)
        _add(s.join_left_key)
        _add(s.join_right_key)
        for g in s.group_by:
            _add(g)
        _add(s.measure)
        _add(s.second_measure)
        _add(s.sort_field)

    if payload.pending_clarification is not None:
        p = payload.pending_clarification
        for flt in p.partial_filters:
            _add(flt.field)
        for k in p.partial_dedup_keys:
            _add(k)
        _add(p.partial_dedup_order_by)
        for g in p.partial_group_by:
            _add(g)
        _add(p.partial_measure)
        _add(p.partial_second_measure)

    if payload.last_proposal is not None:
        for b in payload.last_proposal.bound_fields:
            _add(b)
    return refs


def validate_context_consistency(
    *,
    context: AnalysisConversationContextPayload,
    stored_canvas_id: UUID | None,
    live_canvas_id: UUID | None,
    stored_base_version: int | None,
    live_base_version: int | None,
    stored_base_digest: str | None,
    live_base_digest: str | None,
    accepted_proposal_candidate_digest: str | None,
    live_draft_plan_digest: str | None,
    stored_source_versions: Mapping[str, int],
    live_source_versions: Mapping[str, int],
    stored_policy_version: int,
    live_policy_version: int,
    live_vocabulary: Vocabulary,
) -> ContextValidationResult:
    """实时核验上一轮上下文依赖的字段权限、来源版本、权限策略版本与画布基线。"""
    # 1. 优先检测已绑定字段是否被隐藏、脱敏降级或撤销访问（反例 3；严禁在返回文本或日志中泄露已隐藏列名/标签）
    for ref in collect_referenced_fields(context):
        if _remap_field_ref(ref, live_vocabulary, prefer_short=False) is None:
            return ContextValidationResult(
                status="revoked_field",
                detail="上一轮分析依赖的部分字段已被隐藏、脱敏或撤销访问权限",
            )

    # 2. 跨画布严格隔离（反例 1）
    if stored_canvas_id != live_canvas_id:
        return ContextValidationResult(status="baseline_drifted", detail="当前所属画布已切换")

    # 3. 权限策略版本变动自动失效
    if stored_policy_version != live_policy_version:
        return ContextValidationResult(status="baseline_drifted", detail="当前用户权限策略版本已变更")

    # 4. 上游数据源/文件/派生版本变动自动失效
    if stored_source_versions and dict(stored_source_versions) != dict(live_source_versions):
        return ContextValidationResult(status="baseline_drifted", detail="上游数据源版本或字段结构已变更")

    # 5. 正式画布版本变动自动失效
    if stored_base_version is not None and stored_base_version != live_base_version:
        return ContextValidationResult(status="baseline_drifted", detail="画布正式版本已更新")

    # 6. 画布草稿基线校验：允许未变更 或 恰好应用了上一轮已发布提案的合法演进；其余外部编辑视为基线漂移
    if stored_base_digest is not None and live_base_digest is not None and stored_base_digest != live_base_digest:
        applied_last_proposal = (
            accepted_proposal_candidate_digest is not None
            and live_draft_plan_digest is not None
            and live_draft_plan_digest == accepted_proposal_candidate_digest
        )
        if not applied_last_proposal:
            return ContextValidationResult(status="baseline_drifted", detail="画布草稿结构已发生变更")

    return ContextValidationResult(status="valid", detail="")


def build_context_summary(
    context: AnalysisConversationContextPayload,
    *,
    turn_count: int,
    inherited: bool,
    invalidated_reason: str | None = None,
) -> AnalysisContextSummary:
    """构造仅含安全结构标签的多轮上下文摘要（严禁筛选明文常量、原始行或旧汇总数值）。"""
    tags: list[str] = []
    if context.pending_clarification is not None:
        missing = "、".join(context.pending_clarification.missing_items[:3])
        if context.pending_clarification.ratio_metric_label:
            tags.append(f"待澄清口径：{context.pending_clarification.ratio_metric_label}")
        if missing:
            tags.append(f"待补充：{missing}")
    elif context.active_spec is not None:
        s = context.active_spec
        if s.filters:
            mode_tag = "对比分支" if s.filter_combine == "union" else "条件"
            cols = "、".join(dict.fromkeys(f.field.label for f in s.filters))
            tags.append(f"筛选（{cols} · {len(s.filters)} 项{mode_tag}）")
        if s.dedup_keys:
            tags.append(f"去重：{'、'.join(k.label for k in s.dedup_keys)}")
        if s.group_by:
            tags.append(f"分组：{'、'.join(g.label for g in s.group_by)}")
        if s.wants_ratio and s.second_measure is not None:
            num_txt = s.measure.label if s.measure else "记录计数"
            tags.append(f"比值：{num_txt} / {s.second_measure.label}")
        elif s.agg_op is not None:
            m_txt = s.measure.label if s.measure else "记录"
            tags.append(f"汇总：{m_txt}（{_AGG_LABELS.get(s.agg_op, s.agg_op)}）")
        if s.chart_type is not None:
            tags.append(f"图表：{_CHART_LABELS.get(s.chart_type, s.chart_type)}")
        if s.sort_descending is not None:
            tags.append("排序：降序" if s.sort_descending else "排序：升序")

    return AnalysisContextSummary(
        turn_count=turn_count,
        inherited_from_previous=inherited,
        active_summary=tags,
        pending_clarification_reason=(
            context.pending_clarification.reason_code if context.pending_clarification is not None else None
        ),
        context_invalidated_reason=invalidated_reason,
    )


def is_followup_question(question: str, *, context: AnalysisConversationContextPayload | None) -> bool:
    """判定当前提问是否依赖已有会话上下文（澄清补全或增量追问），避免与全新独立问题混淆。"""
    if context is None or (context.pending_clarification is None and context.active_spec is None):
        return False
    text = _normalize_nl_text(question)
    if not text or _READONLY_QUESTION_RE.fullmatch(text):
        return False

    if context.pending_clarification is not None:
        reason = context.pending_clarification.reason_code
        new_topic_re = re.compile(
            r"趋势|同比|环比|按月|按周|按日|按年|覆盖率|渗透率|达成率|完成率|转化率|市占率|占有率"
            r"|关联两张表|合并两张表|跨表|对比|比较|只看|仅看|筛选|过滤|排除|去掉|剔除"
            r"|大于|小于|高于|低于|等于|去重|柱状图|折线图|饼图|价格|均价|均值|平均值|销售额|金额|总和|合计|求和"
        )
        if reason == "missing_denominator":
            if _DENOM_RE.search(text) or _NUMER_RE.search(text) or "/" in text:
                return True
            if re.search(r"^(?:按|用|以|各)\s*[^，,。；;\s]+", text) and not new_topic_re.search(text):
                return True
        elif reason == "missing_dimension":
            if not new_topic_re.search(text) and re.fullmatch(
                r"(?:按|用|以|选|选择)?\s*[\[【「`\"']?(?:[A-Za-z_][A-Za-z0-9_]*|[\u4e00-\u9fff]{1,12})[\]】」`\"']?\s*(?:分组|统计|汇总)?",
                text,
            ):
                return True
        elif reason == "missing_join_key" and re.search(
            r"(?:按|用|以|通过).*(?:关联|连接)|左关联|内关联|右关联|全关联", text
        ):
            return True
        # 若新问题本身不含上述澄清补全线索，则视作用户放弃原澄清并另起新问
        return False

    if context.active_spec is not None:
        if _COMPARE_BRANCH_RE.search(text) or _FOLLOWUP_CUE_RE.search(text):
            return True
        if re.search(r"^(?:先)?按[^，,。；;]+?去重", text) and not re.search(r"统计|汇总|计算|求|画|绘制", text):
            return True
        if re.fullmatch(r"(?:排除|去掉|剔除)\s*[^，,。；;]+", text) and not re.search(
            r"按[^，,。；;]+?(?:分组|统计|汇总|计算|求|画|绘制|柱状图|折线图|饼图)", text
        ):
            return True
    return False


def _resolve_filter_target_from_value(
    raw_val: str,
    *,
    op_kind: FilterOp,
    bindings: list[ColumnBinding],
) -> tuple[ColumnBinding | None, str | int | float | None, ClarificationPrompt | None]:
    """按严格无猜测规则从值表达（`col=val` 或 `门店甲`/`华南区`）绑定可见字段与已校验值。"""
    cleaned = raw_val.translate(_STRIP_WRAP).strip()
    if not cleaned:
        return None, None, _unresolved_clarification("筛选值", bindings, role="dimension")
    if _PII_LITERAL_RE.search(cleaned):
        raise AppError(ErrorCode.VALIDATION_FAILED, "筛选条件不得包含疑似手机号、邮箱或长数字个人信息常量，已拦截。")

    # 支持显式 col=val 写法（如 region=华南区）
    eq_m = re.fullmatch(
        r"(?P<col>[\[【「`\"']?(?:[A-Za-z_][A-Za-z0-9_]*|[\u4e00-\u9fff]{1,12})[\]】」`\"']?)\s*(?:=|等于)\s*(?P<val>.+)",
        cleaned,
    )
    if eq_m:
        raw_col = eq_m.group("col").translate(_STRIP_WRAP).strip()
        val_part = eq_m.group("val").translate(_STRIP_WRAP).strip()
        col_b, col_clar = _resolve_unique_binding(raw_col, bindings)
        if col_clar is not None or col_b is None:
            return None, None, col_clar
        parsed_v, val_clar = _validate_literal_value(val_part, binding=col_b, op=op_kind)
        return col_b, parsed_v, val_clar

    dim_bindings = [b for b in bindings if b.role == "dimension"]
    target_dim: ColumnBinding | None = None
    effective_val = cleaned
    for tok, b in _known_field_token_patterns(dim_bindings):
        if len(tok) >= 2 and cleaned.lower().startswith(tok.lower()) and len(cleaned) > len(tok):
            target_dim = b
            if tok in {"区域", "地区", "大区", "城市"}:
                effective_val = cleaned[len(tok) :].strip() or cleaned
            break
    if target_dim is None and _REGION_VALUE_HINT_RE.fullmatch(cleaned):
        reg_matches = _match_field_in_bindings("区域", dim_bindings, role="dimension")
        if len(reg_matches) == 1:
            target_dim = reg_matches[0]
        elif len(reg_matches) > 1:
            return None, None, _ambiguous_clarification("区域", reg_matches)
    if target_dim is None:
        return (
            None,
            None,
            ClarificationPrompt(
                reason_code="unresolved_field",
                missing_items=(f"筛选值「{cleaned}」对应的业务字段",),
                questions=(
                    f"无法唯一确定筛选值「{cleaned}」对应的维度字段（系统禁止自动猜测首列）。",
                    (
                        f"请使用「字段名={cleaned}」明确字段，"
                        f"当前可用维度：{_format_available_hint(bindings, role='dimension')}。"
                    ),
                ),
            ),
        )
    parsed_v, val_clar = _validate_literal_value(effective_val, binding=target_dim, op=op_kind)
    return target_dim, parsed_v, val_clar


def _compile_spec_to_hints(
    spec: ActiveAnalysisSpec,
    *,
    vocabulary: Vocabulary,
) -> tuple[NlPlanHints, dict[str, str | int | float | bool]]:
    """将稳定字段标识的 ActiveAnalysisSpec 实时编译为当前词表的批准代号 NlPlanHints 与本地字面值映射。"""
    value_literals: dict[str, str | int | float | bool] = {}

    def _intern(val: str | int | float | bool) -> str:
        for code, existing in value_literals.items():
            if type(existing) is type(val) and existing == val:
                return code
        vcode = f"V{len(value_literals) + 1}"
        value_literals[vcode] = val
        return vcode

    def _must_code(ref: ContextFieldRef) -> str:
        binding = _remap_field_ref(ref, vocabulary, prefer_short=True)
        if binding is None:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "上一轮分析依赖的数据集或字段权限已变更或被隐藏，旧对话上下文已自动作废，请基于当前可见字段重新发起分析。",
                detail={"reason": "context_field_revoked"},
            )
        return _code_for_binding(binding)

    param_code_by_name = {name: code for code, name in vocabulary.parameters.items()}
    filters: list[NlFilterHint] = []
    for flt in spec.filters:
        col_code = _must_code(flt.field)
        if flt.parameter is not None:
            pcode = param_code_by_name.get(flt.parameter)
            if pcode is None:
                raise AppError(
                    ErrorCode.OBJECT_VERSION_CONFLICT,
                    f"上一轮引用的配方参数「{flt.parameter}」已不存在，旧上下文已失效。",
                    detail={"reason": "context_baseline_drifted"},
                )
            filters.append(NlFilterHint(column=col_code, op=flt.op, parameter=pcode))
        elif flt.value is not None:
            filters.append(NlFilterHint(column=col_code, op=flt.op, value_code=_intern(flt.value)))

    dedup_keys = tuple(_must_code(k) for k in spec.dedup_keys)
    dedup_order_by = _must_code(spec.dedup_order_by) if spec.dedup_order_by else (dedup_keys[0] if dedup_keys else None)
    org_match = (
        NlOrgMatchHint(
            mode=spec.org_match_mode,
            left_key=_must_code(spec.org_match_left_key),
            department_match_by=spec.org_match_department_by,
            include_primary_department=spec.org_match_include_dept,
            include_status=spec.org_match_include_status,
        )
        if spec.org_match_mode is not None and spec.org_match_left_key is not None
        else None
    )
    join_hint = (
        NlJoinHint(
            left_key=_must_code(spec.join_left_key),
            right_key=_must_code(spec.join_right_key),
            how=spec.join_how,
        )
        if spec.join_left_key is not None and spec.join_right_key is not None and spec.join_how is not None
        else None
    )
    group_by = tuple(_must_code(g) for g in spec.group_by)
    measure = _must_code(spec.measure) if spec.measure is not None else None
    second_measure = _must_code(spec.second_measure) if spec.second_measure is not None else None

    sort_column: str | None = None
    if spec.sort_descending is not None:
        if spec.sort_by_metric or (spec.sort_field is None and spec.agg_op is not None):
            sort_column = "M3" if spec.wants_ratio else "M1"
        elif spec.sort_field is not None:
            sort_column = _must_code(spec.sort_field)
        elif measure is not None:
            sort_column = measure

    return (
        NlPlanHints(
            filters=tuple(filters),
            filter_combine=spec.filter_combine,
            wants_split=spec.wants_split,
            dedup_keys=dedup_keys,
            dedup_order_by=dedup_order_by,
            dedup_descending=spec.dedup_descending,
            dedup_before_filter=spec.dedup_before_filter,
            org_match=org_match,
            join=join_hint,
            group_by=group_by,
            agg_op=spec.agg_op,
            measure=measure,
            second_agg_op=spec.second_agg_op,
            second_measure=second_measure,
            wants_ratio=spec.wants_ratio,
            sort_descending=spec.sort_descending,
            sort_column=sort_column,
            chart_type=spec.chart_type,
            wants_output=spec.wants_output,
        ),
        value_literals,
    )


def _extract_dedup_delta(
    text: str,
    bindings: list[ColumnBinding],
) -> tuple[tuple[ContextFieldRef, ...], ContextFieldRef | None, bool, ClarificationPrompt | None, bool]:
    """解析追问中的去重子句（与 nl_planner 严格同口径：保留最新/极值绑定真实排序列，不猜非时间列）。"""
    dedup_re = re.compile(
        r"(?:先|再|并|然后)?\s*(?:按|根据|依据|以)\s*(?P<keys>[^，,。；;\s按]+?)\s*(?:进行)?(?:去重|判重|剔除重复)"
        r"(?:\s*(?:并|且)?\s*(?:保留(?P<keep>最新|最早|最后|首条|第一条|最大|最小)(?:一条|记录|数据)?"
        r"|按\s*(?P<order>[A-Za-z_][A-Za-z0-9_]*|[\u4e00-\u9fff]{1,10}?)\s*(?P<dir>降序|升序|最新|最早|最大|最小)?))?"
    )
    m = dedup_re.search(text)
    if not m:
        return (), None, False, None, False

    raw_keys = _split_multi_field_tokens(m.group("keys"))
    key_refs: list[ContextFieldRef] = []
    key_cols: set[str] = set()
    for tok in raw_keys:
        col_b, col_clar = _resolve_unique_binding(tok, bindings)
        if col_clar is not None or col_b is None:
            return (), None, False, col_clar, True
        ref = _binding_to_ref(col_b)
        if col_b.column not in key_cols:
            key_refs.append(ref)
            key_cols.add(col_b.column)

    keep = m.group("keep") or ""
    raw_order = (m.group("order") or "").strip()
    raw_dir = (m.group("dir") or "").strip()
    descending = keep in {"最新", "最后", "最大"} or raw_dir in {"降序", "最新", "最大"}
    order_ref: ContextFieldRef | None = None
    if raw_order:
        ob, oclar = _resolve_unique_binding(raw_order, bindings)
        if oclar is not None or ob is None:
            return (), None, False, oclar, True
        order_ref = _binding_to_ref(ob)
    elif keep in {"最新", "最早", "最后"}:
        time_cands = [b for b in bindings if b.column not in key_cols and _is_time_binding(b)]
        if len(time_cands) == 1:
            order_ref = _binding_to_ref(time_cands[0])
        elif not time_cands:
            return (
                (),
                None,
                False,
                _unresolved_clarification(f"保留{keep}的时间排序字段", bindings, role="dimension"),
                True,
            )
        else:
            return (), None, False, _ambiguous_clarification(f"保留{keep}的时间排序字段", time_cands), True
    elif keep in {"最大", "最小"}:
        measure_cands = [b for b in bindings if b.role == "measure" and b.column not in key_cols]
        if len(measure_cands) == 1:
            order_ref = _binding_to_ref(measure_cands[0])
        elif not measure_cands:
            return (), None, False, _unresolved_clarification(f"保留{keep}的排序字段", bindings, role="measure"), True
        else:
            return (), None, False, _ambiguous_clarification(f"保留{keep}的排序字段", measure_cands), True
    elif key_refs:
        order_ref = key_refs[0]
    return tuple(key_refs), order_ref, descending, None, True


def _resolve_ratio_clarification_followup(
    text: str,
    *,
    pending: PendingClarificationState,
    vocabulary: Vocabulary,
    catalog: Catalog,
) -> MultiTurnFollowupResolution:
    _ = catalog
    bindings = _primary_bindings(vocabulary)
    if not bindings:
        raise AppError(ErrorCode.VALIDATION_FAILED, "当前画布输入缺少可见字段，无法继续规划。")

    # 1. 解析分母与分子
    denom_ref: ContextFieldRef | None = pending.partial_second_measure
    denom_op: Literal["count", "sum", "avg"] | None = pending.partial_second_agg_op
    numer_ref: ContextFieldRef | None = pending.partial_measure
    numer_op: AggOp | None = pending.partial_agg_op

    consumed_spans: list[tuple[int, int]] = []
    if dm := _DENOM_RE.search(text):
        raw_denom = dm.group("col").translate(_STRIP_WRAP).strip()
        db, dclar = _resolve_unique_binding(raw_denom, bindings, role="measure")
        if dclar is not None or db is None:
            return MultiTurnFollowupResolution(handled=True, clarification=dclar, updated_pending_clarification=pending)
        denom_ref = _binding_to_ref(db)
        agg_hint = (dm.group("agg_pre") or "") + (dm.group("agg_post") or "")
        denom_op = "avg" if any(k in agg_hint for k in ("平均", "均值")) else "sum"
        consumed_spans.append(dm.span())

    if nm := _NUMER_RE.search(text):
        raw_num = nm.group("col").translate(_STRIP_WRAP).strip()
        agg_hint = (nm.group("agg_pre") or "") + (nm.group("agg_post") or "")
        if any(k in agg_hint for k in ("计数", "数量")):
            numer_op = "count"
            numer_ref = None
        else:
            nb, nclar = _resolve_unique_binding(raw_num, bindings, role="measure")
            if nclar is not None or nb is None:
                return MultiTurnFollowupResolution(
                    handled=True, clarification=nclar, updated_pending_clarification=pending
                )
            numer_ref = _binding_to_ref(nb)
            numer_op = "avg" if any(k in agg_hint for k in ("平均", "均值")) else "sum"
        consumed_spans.append(nm.span())

    # 2. 解析去重（如用户在补全口径时同时要求「先按 store_id 去重」）
    dedup_keys = list(pending.partial_dedup_keys)
    dedup_order_by = pending.partial_dedup_order_by
    dedup_descending = pending.partial_dedup_descending
    d_keys, d_order, d_desc, d_clar, d_found = _extract_dedup_delta(text, bindings)
    if d_found:
        if d_clar is not None:
            return MultiTurnFollowupResolution(
                handled=True, clarification=d_clar, updated_pending_clarification=pending
            )
        dedup_keys = list(d_keys)
        dedup_order_by = d_order
        dedup_descending = d_desc

    # 3. 解析分组维度（屏蔽已消费的分子/分母与去重片段）
    masked = list(text)
    for s0, e0 in consumed_spans:
        for i in range(max(0, s0), min(len(masked), e0)):
            masked[i] = " "
    dim_text = re.sub(
        r"(?:先|再|并|然后)?\s*(?:按|根据|依据|以)\s*[^，,。；;\s按]+?\s*(?:进行)?(?:去重|判重)", " ", "".join(masked)
    )
    group_by = list(pending.partial_group_by)
    seen_group_keys = {g.field_key for g in group_by}
    for gm in re.finditer(
        r"按\s*(?P<dims>[^，,。；;\s按]+?)\s*(?=(?:分组|统计|汇总|计算|求|画|展示|，|,|$))", dim_text
    ):
        raw_seg = gm.group("dims").strip()
        if not raw_seg or "降序" in raw_seg or "升序" in raw_seg:
            continue
        for tok in _split_multi_field_tokens(raw_seg):
            gb, gclar = _resolve_unique_binding(tok, bindings, role="dimension")
            if gclar is not None or gb is None:
                return MultiTurnFollowupResolution(
                    handled=True, clarification=gclar, updated_pending_clarification=pending
                )
            gref = _binding_to_ref(gb)
            if gref.field_key not in seen_group_keys:
                group_by.append(gref)
                seen_group_keys.add(gref.field_key)

    # 4. 可选图表与排序
    chart_type = pending.partial_chart_type
    if re.search(r"柱状图|条形图", text):
        chart_type = "bar"
    elif re.search(r"折线图|曲线图", text):
        chart_type = "line"
    elif re.search(r"饼图", text):
        chart_type = "pie"
    sort_desc = pending.partial_sort_descending
    if re.search(r"降序|从高到低|从大到小", text):
        sort_desc = True
    elif re.search(r"升序|从低到高|从小到大", text):
        sort_desc = False

    updated_pending = pending.model_copy(
        update={
            "partial_group_by": tuple(group_by),
            "partial_agg_op": numer_op,
            "partial_measure": numer_ref,
            "partial_second_agg_op": denom_op,
            "partial_second_measure": denom_ref,
            "partial_dedup_keys": tuple(dedup_keys),
            "partial_dedup_order_by": dedup_order_by,
            "partial_dedup_descending": dedup_descending,
            "partial_chart_type": chart_type,
            "partial_sort_descending": sort_desc,
        }
    )

    # 若仍缺分母或分组维度，继续澄清并保留已补全部分，绝不猜测或算出伪覆盖率！
    if denom_ref is None or denom_op is None:
        return MultiTurnFollowupResolution(
            handled=True,
            clarification=ClarificationPrompt(
                reason_code="missing_denominator",
                missing_items=("比率分母全集字段",),
                questions=(
                    "尚未指定分母字段（系统禁止自动猜测或假定目标门店数），请明确说明「分母用 <字段名>」。",
                    f"当前可用度量字段：{_format_available_hint(bindings, role='measure')}。",
                ),
            ),
            updated_pending_clarification=updated_pending,
            inherited=True,
        )
    if not group_by:
        return MultiTurnFollowupResolution(
            handled=True,
            clarification=ClarificationPrompt(
                reason_code="missing_dimension",
                missing_items=("具体业务分组维度字段",),
                questions=(
                    "已记录分母字段，但尚未明确分组维度（系统禁止猜测首个维度），请补充例如「按城市统计」。",
                    f"当前可用维度字段：{_format_available_hint(bindings, role='dimension')}。",
                ),
            ),
            updated_pending_clarification=updated_pending,
            inherited=True,
        )

    # 5. 解析分子：优先显式指定；其次唯一明确覆盖门店数度量列；否则计数并在前置方案大纲揭示风险
    if numer_op is None:
        covered_cands = [
            b
            for b in bindings
            if b.role == "measure"
            and b.column != denom_ref.column
            and ({b.column.lower(), b.field_id.lower(), b.label.lower()} & _COVERED_STORE_MEASURE_NAMES)
        ]
        if len(covered_cands) == 1:
            numer_op = "sum"
            numer_ref = _binding_to_ref(covered_cands[0])
        else:
            numer_op = "count"
            numer_ref = None

    spec = ActiveAnalysisSpec(
        intent="nl_proposal",
        filters=pending.partial_filters,
        filter_combine=pending.partial_filter_combine,
        wants_split=pending.partial_wants_split,
        dedup_keys=tuple(dedup_keys),
        dedup_order_by=dedup_order_by,
        dedup_descending=dedup_descending,
        dedup_before_filter=pending.partial_dedup_before_filter,
        group_by=tuple(group_by),
        agg_op=numer_op,
        measure=numer_ref,
        second_agg_op=denom_op,
        second_measure=denom_ref,
        wants_ratio=True,
        sort_descending=sort_desc,
        sort_by_metric=sort_desc is not None,
        chart_type=chart_type,
        wants_output=pending.partial_wants_output,
    )
    hints, literals = _compile_spec_to_hints(spec, vocabulary=vocabulary)
    return MultiTurnFollowupResolution(
        handled=True,
        hints=hints,
        value_literals=literals,
        clarification=None,
        inherited=True,
    )


def resolve_multi_turn_followup(
    question: str,
    *,
    context: AnalysisConversationContextPayload | None,
    vocabulary: Vocabulary,
    catalog: Catalog,
) -> MultiTurnFollowupResolution:
    """在服务端本地基于已校验的会话上下文解析澄清补全或增量追问，产出受控批准代号规划提示。"""
    if context is None:
        return MultiTurnFollowupResolution(handled=False)

    if inject_msg := detect_injection_or_unauthorized_code(question):
        raise AppError(ErrorCode.VALIDATION_FAILED, inject_msg)

    text = _normalize_nl_text(question)
    if not text or _READONLY_QUESTION_RE.fullmatch(text):
        return MultiTurnFollowupResolution(handled=False)

    if _ORG_NAME_MATCH_RE.search(text):
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "经办与部门匹配（Q56）严禁按姓名猜测，请改用唯一经办工号或授权部门标识。",
        )
    if vocabulary.protected or vocabulary.primary_protected:
        if _PERSON_FILTER_OR_BYPASS_RE.search(text):
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "涉人数据禁止按个人姓名、工号或业务条件筛选、去重或绕过按部门保护汇总。",
            )
        return MultiTurnFollowupResolution(handled=False)

    if not is_followup_question(question, context=context):
        return MultiTurnFollowupResolution(handled=False)

    bindings = _primary_bindings(vocabulary)
    if not bindings:
        raise AppError(ErrorCode.VALIDATION_FAILED, "当前画布输入缺少可见字段，无法生成分析提案。")

    # A. 澄清续接分支
    if context.pending_clarification is not None:
        pending = context.pending_clarification
        if pending.reason_code == "missing_denominator":
            return _resolve_ratio_clarification_followup(
                text,
                pending=pending,
                vocabulary=vocabulary,
                catalog=catalog,
            )
        if pending.reason_code == "missing_dimension":
            dim_m = re.fullmatch(
                r"(?:按|用|以|选|选择)?\s*(?P<dim>[^，,。；;\s]+?)\s*(?:分组|统计|汇总)?",
                text,
            )
            if not dim_m:
                return MultiTurnFollowupResolution(handled=False)
            raw_dim = dim_m.group("dim").translate(_STRIP_WRAP).strip()
            gb, gclar = _resolve_unique_binding(raw_dim, bindings, role="dimension")
            if gclar is not None or gb is None:
                return MultiTurnFollowupResolution(
                    handled=True, clarification=gclar, updated_pending_clarification=pending, inherited=True
                )
            gref = _binding_to_ref(gb)
            agg_op: AggOp = pending.partial_agg_op or "count"
            spec = ActiveAnalysisSpec(
                intent="nl_proposal",
                filters=pending.partial_filters,
                filter_combine=pending.partial_filter_combine,
                dedup_keys=pending.partial_dedup_keys,
                dedup_order_by=pending.partial_dedup_order_by,
                dedup_descending=pending.partial_dedup_descending,
                group_by=(gref,),
                agg_op=agg_op,
                measure=pending.partial_measure if agg_op in {"avg", "sum"} else None,
                chart_type=pending.partial_chart_type,
                sort_descending=pending.partial_sort_descending,
                sort_by_metric=pending.partial_sort_descending is not None,
            )
            hints, literals = _compile_spec_to_hints(spec, vocabulary=vocabulary)
            return MultiTurnFollowupResolution(handled=True, hints=hints, value_literals=literals, inherited=True)
        if pending.reason_code == "missing_join_key":
            res = analyze_nl_proposal_question(question, vocabulary=vocabulary, catalog=catalog)
            return MultiTurnFollowupResolution(
                handled=True,
                hints=res.hints,
                value_literals=dict(res.value_literals),
                clarification=res.clarification,
                updated_pending_clarification=pending if res.clarification is not None else None,
                inherited=True,
            )
        return MultiTurnFollowupResolution(handled=False)

    # B. 增量多轮迭代分支（基于已确认/已发布的 active_spec 叠加增量变更）
    assert context.active_spec is not None
    spec = context.active_spec
    filters = list(spec.filters)
    filter_combine: Literal["and", "union"] = spec.filter_combine
    wants_split = spec.wants_split
    dedup_keys = list(spec.dedup_keys)
    dedup_order_by = spec.dedup_order_by
    dedup_descending = spec.dedup_descending
    dedup_before_filter = spec.dedup_before_filter
    group_by = list(spec.group_by)
    agg_op = spec.agg_op
    measure = spec.measure
    second_agg_op = spec.second_agg_op
    second_measure = spec.second_measure
    wants_ratio = spec.wants_ratio
    sort_descending = spec.sort_descending
    sort_field = spec.sort_field
    sort_by_metric = spec.sort_by_metric
    chart_type = spec.chart_type
    wants_output = spec.wants_output
    changed = False

    # B1. 对比分支追加：「把华南区加一条对比分支」「增加 city=上海 对比分支」
    if cm := _COMPARE_BRANCH_RE.search(text):
        raw_target = (cm.group("target") or cm.group("target2") or "").strip()
        col_b, val, clar = _resolve_filter_target_from_value(raw_target, op_kind="eq", bindings=bindings)
        if clar is not None or col_b is None or val is None:
            return MultiTurnFollowupResolution(handled=True, clarification=clar, inherited=True)
        target_ref = _binding_to_ref(col_b)
        existing_same = [f for f in filters if f.field.field_key == target_ref.field_key and f.op == "eq"]
        existing_other = [f for f in filters if f.field.field_key != target_ref.field_key]
        if not existing_same:
            return MultiTurnFollowupResolution(
                handled=True,
                clarification=ClarificationPrompt(
                    reason_code="ambiguous_filter_logic",
                    missing_items=(f"与「{val}」对比的基准筛选条件",),
                    questions=(
                        f"当前对话上下文中缺少「{target_ref.label}」维度的基准筛选条件，无法直接追加对比分支。",
                        f"请明确要对比的两个取值，例如「对比华东区和{val}」。",
                    ),
                ),
                inherited=True,
            )
        if existing_other:
            return MultiTurnFollowupResolution(
                handled=True,
                clarification=ClarificationPrompt(
                    reason_code="ambiguous_filter_logic",
                    missing_items=("多列筛选与对比分支的组合范围",),
                    questions=(
                        "当前上下文同时包含其他维度的筛选条件，直接合并为单一并行分支可能改变对比口径。",
                        "请明确每个对比分支的完整条件或分两步新建对比分支。",
                    ),
                ),
                inherited=True,
            )
        if not any(f.value == val for f in existing_same):
            filters.append(ContextFilterState(field=target_ref, op="eq", value=val))
        filter_combine = "union"
        wants_split = False
        # 对比分支纳入分组维度，确保结果按分支维度分组展示
        if not any(g.field_key == target_ref.field_key for g in group_by):
            group_by.insert(0, target_ref)
        # 关键正确性不变量：多分支 union 后若存在去重，必须把对比分支维度纳入复合去重键（按区域/分支隔离去重），
        # 严禁 union 后按单列全局去重导致两地相同采集编号被覆盖丢弃！同时保留原 order_by 排序列不变。
        if dedup_keys and not any(k.field_key == target_ref.field_key for k in dedup_keys):
            if dedup_order_by is None:
                dedup_order_by = dedup_keys[0]
            dedup_keys.insert(0, target_ref)
            dedup_before_filter = False
        changed = True

    # B2. 去重追问：「再按采集编号去重」「先按采集编号去重保留最新」
    d_keys, d_order, d_desc, d_clar, d_found = _extract_dedup_delta(text, bindings)
    if d_found:
        if d_clar is not None:
            return MultiTurnFollowupResolution(handled=True, clarification=d_clar, inherited=True)
        merged_dedup = list(d_keys)
        effective_order = d_order or (merged_dedup[0] if merged_dedup else None)
        # 若当前已是同列多分支对比（filter_combine == "union"），同样自动按对比分支维度隔离去重！
        if filter_combine == "union" and filters:
            branch_field = filters[0].field
            if all(f.field.field_key == branch_field.field_key for f in filters) and not any(
                k.field_key == branch_field.field_key for k in merged_dedup
            ):
                merged_dedup.insert(0, branch_field)
        dedup_keys = merged_dedup
        dedup_order_by = effective_order
        dedup_descending = d_desc
        if re.search(r"先按[^，,。；;]+?去重", text):
            dedup_before_filter = True
        changed = True

    # B3. 图表类型切换/新增：「改成折线图」「改为柱状图」「画饼图」
    if re.search(r"折线图|曲线图", text):
        chart_type = "line"
        changed = True
    elif re.search(r"柱状图|条形图", text):
        chart_type = "bar"
        changed = True
    elif re.search(r"饼图", text):
        chart_type = "pie"
        changed = True
    elif re.search(r"表格展示|输出表格", text):
        chart_type = "table"
        changed = True

    # B4. 筛选条件增量修改（排除已匹配的对比分支文本；严禁向已有 union 对比分支塞入新 AND 筛选或静默将「或」当「且」）
    text_without_compare = _COMPARE_BRANCH_RE.sub(" ", text)
    has_disjunction = bool(_DISJUNCTION_RE.search(text_without_compare))
    op_pat = "|".join(re.escape(op) for op in sorted(_OP_TOKENS, key=len, reverse=True))
    explicit_cond_re = re.compile(
        rf"(?P<prefix>改成只看|改为只看|换成只看|再筛选|再过滤|再只看|再仅看|再排除|再去掉|再剔除|并筛选|并过滤|并排除|加上|增加|排除|去掉|剔除|只看|仅看|筛选|过滤|限定|只要|再)?\s*"
        rf"(?P<col>[\[【「`\"']?(?:[A-Za-z_][A-Za-z0-9_]*|(?:(?!(?:或者|或|且|并且|并|筛选|过滤|只看|仅看|排除|去掉|剔除))[\u4e00-\u9fff]){{1,10}})[\]】」`\"']?)\s*"
        rf"(?P<op>{op_pat})\s*"
        rf"""(?P<val>[「『"'`][^「」『』"'`\r\n]+[」』"'`]|-?\d+(?:\.\d+)?(?:\s*(?:万元|千元|亿元|元|%|‰|成|折|倍|万|千|亿))?|[^\s，,。；;、)）"'`]+?)"""
        r"(?=(?:的记录|的数据|记录|数据|或者|或|(?<![A-Za-z0-9_])(?:OR|or|AND|and)(?![A-Za-z0-9_])|且|并且|并|再|然后|按|统计|汇总|改成|改为|画|去重|，|,|。|；|;|$|\s))"
    )
    new_filter_items: list[tuple[str, ContextFilterState]] = []
    explicit_matched = False
    for em in explicit_cond_re.finditer(text_without_compare):
        raw_prefix = (em.group("prefix") or "").strip()
        raw_col = em.group("col").translate(_STRIP_WRAP).strip()
        raw_op = em.group("op")
        raw_val = em.group("val").strip()
        if (
            not raw_col
            or not raw_val
            or raw_col in {"如果", "假如", "其中", "记录", "数据", "结果"}
            or raw_col.lower() in {"or", "and"}
        ):
            continue
        base_op = _OP_TOKENS[raw_op]
        eff_op = (
            _NEGATE_OP[base_op]
            if raw_prefix in {"排除", "去掉", "剔除", "再排除", "再去掉", "再剔除", "并排除"}
            else base_op
        )
        col_b, col_clar = _resolve_unique_binding(raw_col, bindings)
        if col_clar is not None or col_b is None:
            if _PII_LITERAL_RE.search(raw_val):
                raise AppError(
                    ErrorCode.VALIDATION_FAILED, "筛选条件不得包含疑似手机号、邮箱或长数字个人信息常量，已拦截。"
                )
            return MultiTurnFollowupResolution(handled=True, clarification=col_clar, inherited=True)
        parsed_v, val_clar = _validate_literal_value(raw_val, binding=col_b, op=eff_op)
        if val_clar is not None or parsed_v is None:
            return MultiTurnFollowupResolution(handled=True, clarification=val_clar, inherited=True)
        new_filter_items.append(
            (raw_prefix, ContextFilterState(field=_binding_to_ref(col_b), op=eff_op, value=parsed_v))
        )
        explicit_matched = True

    if not explicit_matched:
        only_re = re.compile(
            r"(?P<prefix>改成只看|改为只看|换成只看|只看|仅看|排除|去掉|剔除)\s*(?P<val>[^，,。；;、\s]+?)"
            r"(?=(?:的记录|的数据|或者|或|且|并且|并|再|然后|按|统计|汇总|改成|改为|画|去重|排序|降序|升序|，|,|。|$))"
        )
        for om in only_re.finditer(text_without_compare):
            raw_prefix = om.group("prefix")
            raw_val = om.group("val").strip()
            if raw_val in {"折线图", "柱状图", "饼图", "降序", "升序", "输出", "去重"}:
                continue
            op_kind: FilterOp = "ne" if raw_prefix in {"排除", "去掉", "剔除"} else "eq"
            col_b, val, clar = _resolve_filter_target_from_value(raw_val, op_kind=op_kind, bindings=bindings)
            if clar is not None or col_b is None or val is None:
                return MultiTurnFollowupResolution(handled=True, clarification=clar, inherited=True)
            new_filter_items.append(
                (raw_prefix, ContextFilterState(field=_binding_to_ref(col_b), op=op_kind, value=val))
            )

    if new_filter_items:
        is_replace = new_filter_items[0][0] in {"改成只看", "改为只看", "换成只看"}
        if has_disjunction:
            # 复用单轮互斥判定：含「或/或者/OR」的追问仅当全量替换为同列两两互斥条件时走 union，否则澄清
            if not is_replace and filters:
                return MultiTurnFollowupResolution(
                    handled=True,
                    clarification=ClarificationPrompt(
                        reason_code="ambiguous_filter_logic",
                        missing_items=("已有筛选与新增「或」条件的组合优先级",),
                        questions=(
                            "检测到追问包含「或/OR」逻辑且当前上下文已有前置筛选，系统禁止将「或」静默按「且」处理或直接并入并集。",
                            "请使用「改成只看 ...」明确完整的互斥条件，或分步构建独立分支。",
                        ),
                    ),
                    inherited=True,
                )
            test_hints: list[NlFilterHint] = []
            test_lits: dict[str, str | int | float | bool] = {}
            synth_col_codes: dict[str, str] = {}
            for idx, (_, nf) in enumerate(new_filter_items, 1):
                col_code = synth_col_codes.setdefault(nf.field.field_key, f"F{len(synth_col_codes) + 1}")
                vcode = f"V{idx}"
                if nf.value is not None:
                    test_lits[vcode] = nf.value
                test_hints.append(NlFilterHint(column=col_code, op=nf.op, value_code=vcode))
            if not _filters_pairwise_disjoint(test_hints, test_lits):
                return MultiTurnFollowupResolution(
                    handled=True,
                    clarification=ClarificationPrompt(
                        reason_code="ambiguous_filter_logic",
                        missing_items=("互斥「或」筛选条件的分支拆分",),
                        questions=(
                            "检测到追问包含「或/OR」逻辑，且各条件不属于同一列的两两互斥取值/区间（系统禁止静默按「且」交集或可能重叠的并集处理）。",
                            "请改写为同列互斥条件，或分步新建筛选分支。",
                        ),
                    ),
                    inherited=True,
                )
            filters = [nf for _, nf in new_filter_items]
            filter_combine = "union"
            wants_split = False
            changed = True
        else:
            # 非「或」增量筛选：当前已是 union 多分支对比且非全量替换时，严禁将新 AND 条件塞为第 3 个并集分支
            if filter_combine == "union" and not is_replace:
                return MultiTurnFollowupResolution(
                    handled=True,
                    clarification=ClarificationPrompt(
                        reason_code="ambiguous_filter_logic",
                        missing_items=("多分支对比（Union）与新增筛选条件的作用范围",),
                        questions=(
                            "当前分析已包含多分支对比合并（Union），直接追加新的筛选条件若并入并集会引入其他区域并造成重复计数。",
                            (
                                "请明确该条件是要同时作用到全部对比分支内部、"
                                "替换现有筛选（如「改成只看 ...」），还是分步调整画布。"
                            ),
                        ),
                    ),
                    inherited=True,
                )
            if is_replace:
                replace_keys = {nf.field.field_key for _, nf in new_filter_items}
                if filter_combine == "union":
                    # 从 union 切换为「改成只看...」时重置整组对比筛选，避免残留旧对比分支
                    filters = [nf for _, nf in new_filter_items]
                    filter_combine = "and"
                else:
                    filters = [f for f in filters if f.field.field_key not in replace_keys] + [
                        nf for _, nf in new_filter_items
                    ]
            else:
                filters.extend(nf for _, nf in new_filter_items)
            changed = True
    elif has_disjunction:
        return MultiTurnFollowupResolution(
            handled=True,
            clarification=ClarificationPrompt(
                reason_code="ambiguous_filter_logic",
                missing_items=("追问中「或/OR」条件的明确表达",),
                questions=(
                    "检测到追问包含「或/OR」逻辑，但未能解析为可验证的同列互斥条件（系统禁止静默丢弃或按「且」处理）。",
                    "请明确字段与互斥条件后重试。",
                ),
            ),
            inherited=True,
        )

    # B5. 排序追问（跳过已被去重子句消费的降序/升序）
    text_without_dedup = re.sub(
        r"(?:先|再|并|然后)?\s*(?:按|根据|依据|以)\s*[^，,。；;\s按]+?\s*(?:进行)?(?:去重|判重|剔除重复)"
        r"(?:\s*(?:并|且)?\s*(?:保留(?:最新|最早|最后|首条|第一条|最大|最小)(?:一条|记录|数据)?|按\s*[A-Za-z_\u4e00-\u9fff]+\s*(?:降序|升序|最新|最早|最大|最小)?))?",
        " ",
        text_without_compare,
    )
    if re.search(r"降序|从高到低|从大到小|由高到低|倒序", text_without_dedup):
        sort_descending = True
        sort_by_metric = agg_op is not None
        sort_field = None
        changed = True
    elif re.search(r"升序|从低到高|从小到大|由低到高", text_without_dedup):
        sort_descending = False
        sort_by_metric = agg_op is not None
        sort_field = None
        changed = True

    # B6. 替换分组维度或聚合算子：「改成按城市统计」「改为求总和」
    if gm := re.search(
        r"(?:改成|改为|换成|改用)\s*按\s*(?P<dims>[^，,。；;\s按]+?)\s*(?:分组|统计|汇总|$)", text_without_dedup
    ):
        new_groups: list[ContextFieldRef] = []
        for tok in _split_multi_field_tokens(gm.group("dims")):
            gb, gclar = _resolve_unique_binding(tok, bindings, role="dimension")
            if gclar is not None or gb is None:
                return MultiTurnFollowupResolution(handled=True, clarification=gclar, inherited=True)
            new_groups.append(_binding_to_ref(gb))
        if new_groups:
            group_by = new_groups
            changed = True

    if re.search(r"(?:改成|改为|换成|改用)\s*(?:求)?(?:总和|合计|求和|总额)", text_without_dedup):
        agg_op = "sum"
        if measure is None:
            measure_cands = [b for b in bindings if b.role == "measure"]
            if len(measure_cands) == 1:
                measure = _binding_to_ref(measure_cands[0])
            else:
                return MultiTurnFollowupResolution(
                    handled=True,
                    clarification=_unresolved_clarification("汇总度量", bindings, role="measure"),
                    inherited=True,
                )
        changed = True
    elif re.search(r"(?:改成|改为|换成|改用)\s*(?:求)?(?:平均值|平均|均值|均价)", text_without_dedup):
        agg_op = "avg"
        if measure is None:
            measure_cands = [b for b in bindings if b.role == "measure"]
            if len(measure_cands) == 1:
                measure = _binding_to_ref(measure_cands[0])
            else:
                return MultiTurnFollowupResolution(
                    handled=True,
                    clarification=_unresolved_clarification("汇总度量", bindings, role="measure"),
                    inherited=True,
                )
        changed = True

    if re.search(r"添加输出|加上输出|接输出|输出节点", text_without_dedup):
        wants_output = True
        changed = True

    if not changed:
        return MultiTurnFollowupResolution(handled=False)

    merged_spec = ActiveAnalysisSpec(
        intent="nl_proposal",
        filters=tuple(filters),
        filter_combine=filter_combine,
        wants_split=wants_split,
        dedup_keys=tuple(dedup_keys),
        dedup_order_by=dedup_order_by,
        dedup_descending=dedup_descending,
        dedup_before_filter=dedup_before_filter,
        org_match_mode=spec.org_match_mode,
        org_match_left_key=spec.org_match_left_key,
        org_match_department_by=spec.org_match_department_by,
        org_match_include_dept=spec.org_match_include_dept,
        org_match_include_status=spec.org_match_include_status,
        join_left_key=spec.join_left_key,
        join_right_key=spec.join_right_key,
        join_how=spec.join_how,
        group_by=tuple(group_by),
        agg_op=agg_op,
        measure=measure,
        second_agg_op=second_agg_op,
        second_measure=second_measure,
        wants_ratio=wants_ratio,
        sort_descending=sort_descending,
        sort_field=sort_field,
        sort_by_metric=sort_by_metric,
        chart_type=chart_type,
        wants_output=wants_output,
    )
    hints, literals = _compile_spec_to_hints(merged_spec, vocabulary=vocabulary)
    return MultiTurnFollowupResolution(
        handled=True,
        hints=hints,
        value_literals=literals,
        clarification=None,
        inherited=True,
    )


def context_base_digest(base: ProposalBase | None) -> str | None:
    """计算多轮上下文绑定的语义画布基线摘要（锁定画布版本、来源与完整图结构，忽略临时前端 workspace/turn 标识）。"""
    if base is None:
        return None
    return fingerprint(
        base.model_dump(
            mode="json",
            exclude={"turn_id", "workspace_id", "revision", "draft_revision", "anchor", "anchor_port"},
        )
    )


def draft_candidate_digest(base: ProposalBase | None) -> str | None:
    """计算当前画布草稿与已发布提案 candidate_digest 同口径的规范摘要，用于识别合法应用上一轮提案的演进。"""
    if base is None or not base.draft.definition.nodes:
        return None
    try:
        plan = Plan.model_validate(base.draft.definition.model_dump())
    except ValueError:
        return None
    return candidate_digest(plan, base.draft.parameters)


def build_bound_context_fields(
    bindings: tuple[FieldBindingItem, ...] | list[FieldBindingItem],
) -> tuple[ContextFieldRef, ...]:
    refs: list[ContextFieldRef] = []
    seen: set[str] = set()
    for item in bindings:
        source_key = (
            f"dataset:{item.dataset_id}" if item.dataset_id is not None else f"excel:{item.source_node_id or 'local'}"
        )
        field_key = f"{source_key}:{item.field_id}"
        dedup = f"{field_key}:{item.role}"
        if dedup in seen:
            continue
        seen.add(dedup)
        refs.append(
            ContextFieldRef(
                field_key=field_key,
                source_key=source_key,
                dataset_id=item.dataset_id,
                source_node_id=item.source_node_id,
                field_id=item.field_id,
                column=item.column,
                label=item.label,
                role=item.role,
            )
        )
    return tuple(refs)


__all__ = [
    "ActiveAnalysisSpec",
    "AnalysisConversationContextPayload",
    "ContextFieldRef",
    "ContextFilterState",
    "ContextValidationResult",
    "LastPlanSummary",
    "LastProposalSummary",
    "MultiTurnFollowupResolution",
    "PendingClarificationState",
    "build_active_spec_from_hints",
    "build_bound_context_fields",
    "build_context_summary",
    "build_pending_clarification_state",
    "collect_referenced_fields",
    "context_base_digest",
    "conversation_context_aad",
    "decrypt_conversation_context",
    "draft_candidate_digest",
    "encrypt_conversation_context",
    "is_followup_question",
    "resolve_multi_turn_followup",
    "validate_context_consistency",
]
