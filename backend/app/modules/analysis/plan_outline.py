"""Q18 复杂分析任务判定、待确认方案大纲构造与防篡改规格封装（Q2-06 / #381）。

不注册为 AI 工具：本模块仅在服务端本地判定任务复杂度、生成面向人类的结构化方案大纲，
并使用租户认证加密绑定待确认执行规格，绝不直接改图或替代 ADR 0008 写入确认凭证。
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.ai.analysis import Catalog, ClarificationPrompt, FixedCombinePlan, Intent, NlPlanHints
from app.ai.protocol import (
    AnalysisFieldBinding,
    AnalysisPlanOutline,
    AnalysisPlanSource,
    AnalysisPlanStep,
)
from app.core.secret_box import SecretBox, build_secret_aad
from app.db.tenant.analysis import DatasetModelAccessLevel
from app.engine.analytics.sandbox import DEPARTMENT_NAME
from app.modules.analysis.proposal import ColumnBinding, Vocabulary, fingerprint
from app.modules.analysis.schemas import ProposalBase

type _BindingUsage = Literal[
    "group_by",
    "measure",
    "axis",
    "join_key",
    "filter",
    "deduplicate",
    "org_match",
    "sort",
    "select",
    "code_input",
    "candidate",
]

_OP_LABELS: Mapping[str, str] = {
    "eq": "等于",
    "ne": "不等于",
    "gt": "大于",
    "ge": "大于等于",
    "lt": "小于",
    "le": "小于等于",
}

_AGG_LABELS: Mapping[str, str] = {
    "distinct_person": "去重人数",
    "count": "记录计数",
    "sum": "合计",
    "avg": "平均值",
}

_JOIN_LABELS: Mapping[str, str] = {
    "left": "左关联（LEFT JOIN）",
    "inner": "内关联（INNER JOIN）",
    "right": "右关联（RIGHT JOIN）",
    "full": "全关联（FULL JOIN）",
}

_CHART_LABELS: Mapping[str, str] = {
    "bar": "柱状图",
    "line": "折线图",
    "pie": "饼图",
    "table": "透视汇总表",
}


class PlanExecutionSpec(BaseModel):
    """确认方案后从服务端加密存储复原的执行规格（绝不信任确认轮次的客户端提问文本）。"""

    model_config = ConfigDict(extra="forbid")

    intent: Intent
    nl_hints: NlPlanHints | None = None
    fixed_combine: FixedCombinePlan | None = None
    value_literals: dict[str, str | int | float | bool] = Field(default_factory=dict)
    target_group_ref: str | None = None
    target_measure_ref: str | None = None
    target_operation: Literal["distinct_person", "count", "sum", "avg"] | None = None


@dataclass(frozen=True, slots=True)
class PendingAnalysisPlan:
    """待写入数据库并通过 SSE 下发的待确认复杂分析方案上下文。"""

    plan_id: UUID
    outline: AnalysisPlanOutline
    base: ProposalBase
    base_digest: str
    catalog_digest: str
    source_versions: dict[str, int]
    policy_version: int
    intent: str
    spec: PlanExecutionSpec
    expires_at: datetime


def plan_base_digest(base: ProposalBase) -> str:
    """计算方案绑定的画布基线摘要（排除 turn_id，严格锁定工作区、版本、草稿结构、数据源版本与锚点）。"""
    return fingerprint(base.model_dump(mode="json", exclude={"turn_id"}))


def plan_catalog_digest(catalog: Catalog, anchor: str | None, vocabulary: Vocabulary) -> str:
    """计算方案绑定的上游结构与可见列摘要（锁定数据集版本、可见列集合、列序与锚点）。"""
    return fingerprint(
        {
            "catalog": catalog.model_dump(mode="json"),
            "anchor": anchor,
            "columns": dict(sorted(vocabulary.columns.items())),
            "source_versions": dict(sorted(vocabulary.source_versions.items())),
        }
    )


def plan_spec_aad(*, tenant_id: UUID, conversation_id: UUID, plan_id: UUID) -> bytes:
    """构造绑定租户、会话与方案编号的附加认证数据，防止密文跨会话或跨方案挪用。"""
    return build_secret_aad(
        scope="tenant",
        key=f"analysis_plan_confirmation:{conversation_id}:{plan_id}",
        tenant_id=tenant_id,
    )


def encrypt_plan_spec(
    secret_box: SecretBox,
    spec: PlanExecutionSpec,
    *,
    tenant_id: UUID,
    conversation_id: UUID,
    plan_id: UUID,
) -> bytes:
    payload = json.dumps(spec.model_dump(mode="json"), ensure_ascii=False, separators=(",", ":"))
    return secret_box.encrypt(
        payload,
        aad=plan_spec_aad(tenant_id=tenant_id, conversation_id=conversation_id, plan_id=plan_id),
    )


def decrypt_plan_spec(
    secret_box: SecretBox,
    ciphertext: bytes,
    *,
    tenant_id: UUID,
    conversation_id: UUID,
    plan_id: UUID,
) -> PlanExecutionSpec:
    raw = secret_box.decrypt(
        ciphertext,
        aad=plan_spec_aad(tenant_id=tenant_id, conversation_id=conversation_id, plan_id=plan_id),
    )
    return PlanExecutionSpec.model_validate_json(raw)


def _referenced_source_codes(nl_hints: NlPlanHints) -> set[str]:
    codes: set[str] = set()
    refs: list[str] = [
        *(f.column for f in nl_hints.filters),
        *nl_hints.dedup_keys,
        *nl_hints.group_by,
    ]
    if nl_hints.dedup_order_by:
        refs.append(nl_hints.dedup_order_by)
    if nl_hints.org_match:
        refs.append(nl_hints.org_match.left_key)
    if nl_hints.join:
        refs.extend((nl_hints.join.left_key, nl_hints.join.right_key))
    if nl_hints.measure:
        refs.append(nl_hints.measure)
    if nl_hints.second_measure:
        refs.append(nl_hints.second_measure)
    if nl_hints.sort_column and not nl_hints.sort_column.startswith("M"):
        refs.append(nl_hints.sort_column)
    for ref in refs:
        if "." in ref:
            codes.add(ref.split(".", 1)[0])
        elif ref.startswith("F"):
            codes.add("D1")
    return codes


def _count_nl_stages(nl_hints: NlPlanHints) -> int:
    return (
        (1 if nl_hints.join is not None else 0)
        + (1 if nl_hints.org_match is not None else 0)
        + len(nl_hints.filters)
        + (1 if nl_hints.filter_combine == "union" and len(nl_hints.filters) >= 2 else 0)
        + (1 if nl_hints.wants_split and not nl_hints.filters else 0)
        + (1 if nl_hints.dedup_keys else 0)
        + (1 if nl_hints.agg_op is not None else 0)
        + (1 if nl_hints.wants_ratio else 0)
        + (1 if nl_hints.sort_descending is not None else 0)
        + (1 if nl_hints.chart_type is not None else 0)
        + (1 if nl_hints.wants_output else 0)
    )


def assess_plan_complexity(
    intent: str,
    *,
    nl_hints: NlPlanHints | None,
    catalog: Catalog,
    vocabulary: Vocabulary,
) -> tuple[str, ...]:
    """按 Q18 判定任务复杂度：返回空元组代表简单任务（直出提案），非空代表复杂任务（须先确认方案）。"""
    _ = (catalog, vocabulary)
    if intent == "join":
        return ("跨来源数据关联（Join）涉及多表键匹配与行数变化风险，需先确认方案",)
    if intent == "union":
        return ("跨来源追加合并（Union）涉及多表列结构对齐与样本叠加口径，需先确认方案",)
    if intent == "lookup":
        return ("跨来源受控查维并保护汇总涉及多表维度映射，需先确认方案",)
    if intent != "nl_proposal" or nl_hints is None:
        return ()

    reasons: list[str] = []
    if nl_hints.join is not None:
        reasons.append("包含跨来源表关联，需先确认左右来源、关联键与关联方式")
    if nl_hints.org_match is not None:
        reasons.append("包含 Q56 经办/部门受控匹配，需先确认匹配键与冲突处理口径")
    if nl_hints.filter_combine == "union" or nl_hints.wants_split:
        reasons.append("包含多分支对比或条件分流合并，需先确认分支条件与合并口径")
    if nl_hints.dedup_keys:
        reasons.append("包含去重清洗步骤，需先确认去重主键、保留排序依据及与筛选的执行顺序")
    if nl_hints.wants_ratio:
        reasons.append("包含覆盖率/比值衍生计算，需先确认分子分母聚合口径及重复采集风险，禁止未经确认直接生成提案")
    stage_count = _count_nl_stages(nl_hints)
    if stage_count >= 3:
        reasons.append(f"包含 {stage_count} 个连续分析步骤的多步流水线，需先确认步骤顺序与统计口径")
    if nl_hints.join is None and len(_referenced_source_codes(nl_hints)) > 1:
        reasons.append("涉及多个数据来源字段组合，需先确认跨来源分析范围")
    return tuple(reasons)


def _display_field(ref: str, vocabulary: Vocabulary) -> str:
    binding = vocabulary.bindings.get(ref)
    if binding is not None:
        return f"{binding.label}（{binding.column}）" if binding.label != binding.column else binding.label
    if ref == "M1":
        return "汇总指标"
    return vocabulary.columns.get(ref, ref)


def _to_field_binding(binding: ColumnBinding, usage: _BindingUsage) -> AnalysisFieldBinding:
    return AnalysisFieldBinding(
        source_node_id=binding.source_node_id,
        dataset_id=binding.dataset_id,
        source_kind=binding.source_kind,
        port=binding.port,
        field_id=binding.field_id,
        column=binding.column,
        label=binding.label,
        role=binding.role,
        usage=usage,
    )


def _collect_sources(catalog: Catalog, vocabulary: Vocabulary) -> list[AnalysisPlanSource]:
    sources: list[AnalysisPlanSource] = []
    for idx, ds in enumerate(catalog.datasets):
        label = vocabulary.source_labels.get(ds.code, ds.code)
        access = vocabulary.source_access_inputs[idx] if idx < len(vocabulary.source_access_inputs) else None
        source_kind = access.source_kind if access is not None else "external"
        version = vocabulary.source_versions.get(access.source_id) if access is not None else None
        sources.append(
            AnalysisPlanSource(
                source_code=ds.code,
                label=label,
                source_kind=source_kind,
                protected=ds.protected,
                version=version,
            )
        )
    return sources


def _dataset_dimension_bindings(ds_code: str, vocabulary: Vocabulary) -> list[ColumnBinding]:
    prefix = f"{ds_code}."
    seen: set[str] = set()
    items: list[ColumnBinding] = []
    for code, binding in vocabulary.bindings.items():
        if not code.startswith(prefix) or binding.role != "dimension":
            continue
        if binding.code in seen:
            continue
        seen.add(binding.code)
        items.append(binding)
    return items


def resolve_fixed_combine_plan(
    intent: Literal["join", "union", "lookup"],
    *,
    base: ProposalBase,
    catalog: Catalog,
    vocabulary: Vocabulary,
) -> tuple[FixedCombinePlan | None, ClarificationPrompt | None]:
    """为固定跨来源意图（join / union / lookup）本地无歧义绑定来源节点与键列；缺键或歧义一律澄清，严禁猜 F1。"""
    node_id_by_ref = {f"N{i}": n.id for i, n in enumerate(base.draft.definition.nodes, 1)}

    def _unique_root_node(ds_index: int) -> str | None:
        if ds_index >= len(catalog.datasets):
            return None
        roots = catalog.datasets[ds_index].roots
        if len(roots) != 1:
            return None
        return node_id_by_ref.get(roots[0])

    if intent == "union":
        if len(catalog.datasets) < 2:
            return (
                None,
                ClarificationPrompt(
                    reason_code="missing_combine_sources",
                    missing_items=("至少两个已添加到画布的数据来源",),
                    questions=("追加合并至少需要两个已添加到画布的数据来源节点，请先配置输入来源后再发起合并。",),
                ),
            )
        source_codes: list[str] = []
        source_node_ids: list[str] = []
        for idx, ds in enumerate(catalog.datasets):
            root_id = _unique_root_node(idx)
            if root_id is None:
                return (
                    None,
                    ClarificationPrompt(
                        reason_code="missing_combine_sources",
                        missing_items=(f"来源 {vocabulary.source_labels.get(ds.code, ds.code)} 的唯一入口节点",),
                        questions=("存在尚未添加到画布或重复入口的数据来源，请整理画布入口节点后再发起追加合并。",),
                    ),
                )
            source_codes.append(ds.code)
            source_node_ids.append(root_id)
        return (
            FixedCombinePlan(
                intent="union",
                source_codes=tuple(source_codes),
                source_node_ids=tuple(source_node_ids),
            ),
            None,
        )

    if len(catalog.datasets) < 2:
        return (
            None,
            ClarificationPrompt(
                reason_code="missing_join_key",
                missing_items=("至少两个已添加到画布的数据来源与关联键",),
                questions=("跨来源关联/查维至少需要两个已添加到画布的数据来源节点，请先配置两个来源并明确关联键。",),
            ),
        )
    if len(catalog.datasets) > 2:
        source_names = "、".join(vocabulary.source_labels.get(ds.code, ds.code) for ds in catalog.datasets)
        return (
            None,
            ClarificationPrompt(
                reason_code="missing_join_key",
                missing_items=("明确参与关联的两个数据来源与关联键",),
                questions=(
                    f"当前画布包含 {len(catalog.datasets)} 个数据来源（{source_names}），无法自动决定关联哪两张表。",
                    "请明确指定要关联的目标表与关联键列，例如「按 store_id 左关联 门店主表」。",
                ),
            ),
        )

    left_root = _unique_root_node(0)
    right_root = _unique_root_node(1)
    if left_root is None or right_root is None:
        return (
            None,
            ClarificationPrompt(
                reason_code="missing_join_key",
                missing_items=("左右数据来源的唯一入口节点",),
                questions=("请先确保左右两个数据来源在画布中各有唯一入口节点，再发起跨来源关联/查维。",),
            ),
        )

    left_dims = _dataset_dimension_bindings("D1", vocabulary)
    right_dims = _dataset_dimension_bindings("D2", vocabulary)
    left_label = vocabulary.source_labels.get("D1", "D1")
    right_label = vocabulary.source_labels.get("D2", "D2")

    if intent == "join":
        matches: list[tuple[ColumnBinding, ColumnBinding]] = []
        seen_pairs: set[tuple[str, str]] = set()
        for lb in left_dims:
            l_keys = {lb.column.lower(), lb.field_id.lower(), lb.label.lower()}
            for rb in right_dims:
                r_keys = {rb.column.lower(), rb.field_id.lower(), rb.label.lower()}
                if l_keys & r_keys:
                    pair = (lb.code, rb.code)
                    if pair not in seen_pairs:
                        seen_pairs.add(pair)
                        matches.append((lb, rb))
        if not matches:
            l_hint = "、".join(b.column for b in left_dims[:8]) or "无可见维度"
            r_hint = "、".join(b.column for b in right_dims[:8]) or "无可见维度"
            return (
                None,
                ClarificationPrompt(
                    reason_code="missing_join_key",
                    missing_items=("左右表关联键字段",),
                    questions=(
                        f"「{left_label}」与「{right_label}」之间没有可自动确认的同名维度关联列（系统禁止默认猜测首列）。",
                        f"请明确指定左右关联键列与关联方式（左表可用维度：{l_hint}；右表可用维度：{r_hint}）。",
                    ),
                ),
            )
        if len(matches) > 1:
            cand_text = "、".join(f"{lb.label}({lb.column})" for lb, _ in matches[:8])
            return (
                None,
                ClarificationPrompt(
                    reason_code="missing_join_key",
                    missing_items=("唯一明确的关联键字段",),
                    questions=(
                        f"「{left_label}」与「{right_label}」存在多个候选同名维度列（{cand_text}），系统禁止自动猜测首列。",
                        f"请明确指定关联键列，例如「按 {matches[0][0].column} 左关联 {right_label}」。",
                    ),
                ),
            )
        lb, rb = matches[0]
        return (
            FixedCombinePlan(
                intent="join",
                source_codes=("D1", "D2"),
                source_node_ids=(left_root, right_root),
                left_key=lb.code,
                right_key=rb.code,
                how="left",
            ),
            None,
        )

    # intent == "lookup"：左键强制绑定已确认的部门名称列（DEPARTMENT_NAME），右键无歧义绑定部门维度列，严禁猜 F1。
    left_dept_matches = [
        b
        for b in left_dims
        if b.column == DEPARTMENT_NAME
        and (vocabulary.department_ref is None or b.short_code == vocabulary.department_ref)
    ]
    if len(left_dept_matches) != 1 or not catalog.datasets[0].protected:
        return (
            None,
            ClarificationPrompt(
                reason_code="missing_join_key",
                missing_items=("主来源已确认的涉人部门键列",),
                questions=(
                    "受控查维要求主来源为涉人数据集且具备可确认的部门键列（department_name），当前无法自动绑定，禁止猜测首列。",
                ),
            ),
        )
    right_dept_matches = [
        b
        for b in right_dims
        if (b.source_kind == "departments" and b.column == "name")
        or b.column.lower() in {DEPARTMENT_NAME, "name", "dept_name"}
        or b.label in {"部门名称", "部门"}
    ]
    if len(right_dept_matches) != 1:
        r_hint = "、".join(f"{b.label}({b.column})" for b in right_dims[:8]) or "无可见维度"
        return (
            None,
            ClarificationPrompt(
                reason_code="missing_join_key",
                missing_items=("右表部门匹配键列",),
                questions=(
                    f"维度来源「{right_label}」无法唯一确定部门查维键列（当前候选：{r_hint}），系统禁止默认猜测首列。",
                    "请检查维度表部门名称列或明确指定查维字段后再继续。",
                ),
            ),
        )
    allow_right_param_filter = any(p.kind == "dimension" for p in base.draft.parameters)
    return (
        FixedCombinePlan(
            intent="lookup",
            source_codes=("D1", "D2"),
            source_node_ids=(left_root, right_root),
            left_key=left_dept_matches[0].code,
            right_key=right_dept_matches[0].code,
            allow_right_param_filter=allow_right_param_filter,
        ),
        None,
    )


def build_plan_outline(
    *,
    plan_id: UUID,
    turn_id: UUID,
    expires_at: datetime,
    base_version: int | None,
    plan_revision: UUID | None,
    intent: str,
    complexity_reasons: tuple[str, ...],
    nl_hints: NlPlanHints | None,
    fixed_combine: FixedCombinePlan | None = None,
    value_literals: Mapping[str, str | int | float | bool],
    catalog: Catalog,
    vocabulary: Vocabulary,
) -> AnalysisPlanOutline:
    """构造面向用户的结构化复杂分析方案大纲（不含业务行、不含隐秘列、不外发模型）。"""
    steps: list[AnalysisPlanStep] = []
    field_bindings: list[AnalysisFieldBinding] = []
    seen_bindings: set[tuple[str, str]] = set()
    methodology_notes: list[str] = []
    risk_warnings: list[str] = []

    def add_step(node_type: str, action_label: str, summary: str) -> None:
        steps.append(
            AnalysisPlanStep(
                step_no=len(steps) + 1,
                node_type=node_type,
                action_label=action_label,
                summary=summary,
            )
        )

    def add_binding(ref: str, usage: _BindingUsage) -> None:
        binding = vocabulary.bindings.get(ref)
        if binding is None:
            return
        dedup_key = (binding.code, usage)
        if dedup_key in seen_bindings:
            return
        seen_bindings.add(dedup_key)
        field_bindings.append(_to_field_binding(binding, usage))

    sources = _collect_sources(catalog, vocabulary)
    source_label_by_code = {src.source_code: src.label for src in sources}

    if intent == "join":
        if fixed_combine is None or not fixed_combine.left_key or not fixed_combine.right_key or not fixed_combine.how:
            raise ValueError("固定关联方案缺少已绑定的左右键与来源")
        left_name = source_label_by_code.get(fixed_combine.source_codes[0], "主数据来源")
        right_name = source_label_by_code.get(fixed_combine.source_codes[1], "关联数据来源")
        how_label = _JOIN_LABELS.get(fixed_combine.how, fixed_combine.how)
        add_step(
            "join",
            "跨来源关联",
            f"将「{left_name}」与「{right_name}」按 {_display_field(fixed_combine.left_key, vocabulary)} = "
            f"{_display_field(fixed_combine.right_key, vocabulary)} 执行{how_label}",
        )
        add_binding(fixed_combine.left_key, "join_key")
        add_binding(fixed_combine.right_key, "join_key")
        methodology_notes.append(
            f"采用{how_label}合并已确认来源「{left_name}」与「{right_name}」，严格绑定上述关联键列且禁止添加额外未确认步骤。"
        )
        risk_warnings.append("跨来源关联若右表存在重复键可能导致行数放大与汇总偏差，请在生成提案后通过预览核对行数。")
    elif intent == "union":
        if fixed_combine is None or len(fixed_combine.source_codes) < 2:
            raise ValueError("固定追加合并方案缺少已绑定的多个来源")
        names = "、".join(f"「{source_label_by_code.get(code, code)}」" for code in fixed_combine.source_codes)
        add_step("union", "跨来源追加合并", f"按顺序追加合并已确认来源：{names}")
        methodology_notes.append(
            f"严格按上述顺序追加合并 {len(fixed_combine.source_codes)} 个已确认来源，禁止替换来源或添加未确认步骤。"
        )
        risk_warnings.append("追加合并要求各分支列结构与数据类型兼容，未对齐列将以空值补齐。")
    elif intent == "lookup":
        if fixed_combine is None or not fixed_combine.left_key or not fixed_combine.right_key:
            raise ValueError("固定查维方案缺少已绑定的左右键与来源")
        left_name = source_label_by_code.get(fixed_combine.source_codes[0], "主数据来源")
        right_name = source_label_by_code.get(fixed_combine.source_codes[1], "维度来源")
        if fixed_combine.allow_right_param_filter:
            right_key_label = _display_field(fixed_combine.right_key, vocabulary)
            add_step(
                "filter",
                "右表参数筛选（可选）",
                f"可按画布声明的维度参数对「{right_name}」的 {right_key_label} 进行参数筛选",
            )
            add_binding(fixed_combine.right_key, "filter")
        left_key_label = _display_field(fixed_combine.left_key, vocabulary)
        right_key_label = _display_field(fixed_combine.right_key, vocabulary)
        add_step(
            "lookup",
            "受控查维",
            f"按 {left_key_label} = {right_key_label} 将「{right_name}」维度标签映射至「{left_name}」",
        )
        add_step(
            "aggregate",
            "按部门保护汇总",
            f"按 {_display_field(fixed_combine.left_key, vocabulary)} 统计去重人数并强制执行小样本保护抑制",
        )
        add_binding(fixed_combine.left_key, "join_key")
        add_binding(fixed_combine.right_key, "join_key")
        add_binding(fixed_combine.left_key, "group_by")
        methodology_notes.append("受控查维列仅作为固定部门分区的分组标签，下游强制执行涉人保护汇总与小样本抑制。")
        risk_warnings.append("涉人数据查维不得替换人员标识或输出个体明细，受抑制分组不披露精确计数。")
    elif intent == "nl_proposal" and nl_hints is not None:
        if nl_hints.join is not None:
            left_src = source_label_by_code.get(nl_hints.join.left_key.split(".", 1)[0], "主来源")
            right_src = source_label_by_code.get(nl_hints.join.right_key.split(".", 1)[0], "关联来源")
            how_label = _JOIN_LABELS.get(nl_hints.join.how, nl_hints.join.how)
            add_step(
                "join",
                "跨来源关联",
                f"将「{left_src}」与「{right_src}」按 {_display_field(nl_hints.join.left_key, vocabulary)} = "
                f"{_display_field(nl_hints.join.right_key, vocabulary)} 执行{how_label}",
            )
            add_binding(nl_hints.join.left_key, "join_key")
            add_binding(nl_hints.join.right_key, "join_key")
            methodology_notes.append(f"跨来源关联方式为{how_label}，严格绑定指定左右来源节点与键列。")
            risk_warnings.append(
                "跨来源关联若右表存在重复键可能导致行数放大与汇总偏差，请在生成提案后通过预览核对行数。"
            )

        def _format_condition(flt_col: str, flt_op: str, value_code: str | None, param: str | None) -> str:
            op_text = _OP_LABELS.get(flt_op, flt_op)
            if value_code is not None and value_code in value_literals:
                val_text = str(value_literals[value_code])
            elif param is not None:
                val_text = f"参数 {vocabulary.parameters.get(param, param)}"
            else:
                val_text = "指定条件值"
            return f"{_display_field(flt_col, vocabulary)} {op_text}「{val_text}」"

        def _append_filter_steps() -> None:
            if not nl_hints.filters:
                return
            if nl_hints.wants_split:
                flt = nl_hints.filters[0]
                add_binding(flt.column, "filter")
                cond_desc = _format_condition(flt.column, flt.op, flt.value_code, flt.parameter)
                add_step("split", "条件分流", f"按 {cond_desc} 拆分为命中与未命中两条下游分支")
                risk_warnings.append("条件分流会产生命中与未命中两条独立输出分支，请确认后续仅消费目标分支。")
                return
            for flt in nl_hints.filters:
                add_binding(flt.column, "filter")
                cond_desc = _format_condition(flt.column, flt.op, flt.value_code, flt.parameter)
                add_step("filter", "条件筛选", f"筛选 {cond_desc}")
            if nl_hints.filter_combine == "union" and len(nl_hints.filters) >= 2:
                add_step(
                    "union",
                    "多分支合并（Union）",
                    f"将 {len(nl_hints.filters)} 个并行筛选分支结果合并后进入下游汇总",
                )
                methodology_notes.append(
                    "使用多分支独立筛选后追加合并（Union），确保各对比分支独立保留且不误按「且」交集清空样本。"
                )
                risk_warnings.append("多分支对比会新增并行筛选与合并节点，请确认各分支条件互斥，避免同记录重复计入。")

        def _append_dedup_step() -> None:
            if not nl_hints.dedup_keys:
                return
            for key in nl_hints.dedup_keys:
                add_binding(key, "deduplicate")
            key_text = "、".join(_display_field(k, vocabulary) for k in nl_hints.dedup_keys)
            order_ref = nl_hints.dedup_order_by or nl_hints.dedup_keys[0]
            if nl_hints.dedup_order_by:
                add_binding(nl_hints.dedup_order_by, "sort")
            order_text = _display_field(order_ref, vocabulary)
            dir_text = "降序保留最新/最大记录" if nl_hints.dedup_descending else "升序保留首条/最早记录"
            add_step("deduplicate", "按主键去重", f"按 {key_text} 去重，依 {order_text} {dir_text}")
            if nl_hints.filters:
                if nl_hints.dedup_before_filter:
                    methodology_notes.append(
                        f"执行顺序为「先按 {key_text} 去重（{order_text}{dir_text}），"
                        "再执行条件筛选」，避免先筛选改变保留行。"
                    )
                else:
                    methodology_notes.append(
                        f"执行顺序为「先执行条件筛选，再按 {key_text} 去重（{order_text}{dir_text}）」。"
                    )
            else:
                methodology_notes.append(f"按 {key_text} 去重（{order_text}{dir_text}）后再执行后续统计计算。")
            risk_warnings.append("去重会剔除重复记录；请确认去重主键、排序依据及与筛选的先后顺序符合当前业务口径。")

        if nl_hints.dedup_before_filter:
            _append_dedup_step()
            _append_filter_steps()
        else:
            _append_filter_steps()
            _append_dedup_step()

        # 与 proposal._check_nl_proposal 阶段 3 严格一致：org_match 位于筛选与去重之后、分组汇总之前
        if nl_hints.org_match is not None:
            mode_label = "按工号匹配（staff_code）" if nl_hints.org_match.mode == "staff_code" else "按授权部门标识匹配"
            add_step(
                "org_match",
                "经办/部门受控匹配（Q56）",
                f"基于 {_display_field(nl_hints.org_match.left_key, vocabulary)} 执行{mode_label}",
            )
            add_binding(nl_hints.org_match.left_key, "org_match")
            methodology_notes.append("严格遵循 Q56 经办匹配规则：仅按工号或授权部门标识匹配，严禁按姓名模糊关联。")
            risk_warnings.append("经办匹配若遇多部门或冲突记录将按指定冲突策略处理，不自动输出无关人员明细。")

        if nl_hints.agg_op is not None:
            for g in nl_hints.group_by:
                add_binding(g, "group_by")
            if nl_hints.measure:
                add_binding(nl_hints.measure, "measure")
            if nl_hints.second_measure:
                add_binding(nl_hints.second_measure, "measure")
            group_text = "、".join(_display_field(g, vocabulary) for g in nl_hints.group_by) or "全表"
            agg_text = _AGG_LABELS.get(nl_hints.agg_op, nl_hints.agg_op)
            measure_text = _display_field(nl_hints.measure, vocabulary) if nl_hints.measure else "记录"
            if nl_hints.second_agg_op is not None:
                second_agg_text = _AGG_LABELS.get(nl_hints.second_agg_op, nl_hints.second_agg_op)
                second_measure_text = (
                    _display_field(nl_hints.second_measure, vocabulary) if nl_hints.second_measure else "记录"
                )
                add_step(
                    "aggregate",
                    "双指标分组汇总",
                    (
                        f"按 {group_text} 计算分子（{measure_text} 的{agg_text}）"
                        f"与分母（{second_measure_text} 的{second_agg_text}）"
                    ),
                )
                methodology_notes.append(
                    f"汇总口径：按 {group_text} 分别计算分子（{measure_text}{agg_text}）"
                    f"与分母（{second_measure_text}{second_agg_text}）。"
                )
            else:
                add_step("aggregate", "分组汇总", f"按 {group_text} 计算 {measure_text} 的{agg_text}")
                if nl_hints.agg_op == "avg":
                    methodology_notes.append(
                        f"汇总口径：按 {group_text} 对上游有效记录等权计算 {measure_text} 平均值"
                        "（未隐式引入其他加权权重）。"
                    )
                else:
                    methodology_notes.append(f"汇总口径：按 {group_text} 计算 {measure_text} 的{agg_text}。")

        if nl_hints.wants_ratio:
            add_step("post_calc", "计算比值/覆盖率", "基于分子汇总与分母汇总计算比值（M1 / M2）")
            methodology_notes.append("比值口径：采用分子汇总除以分母汇总计算（分母为零时自动返回空值，禁止凭空补数）。")
            if nl_hints.agg_op == "count" and nl_hints.measure is None:
                risk_warnings.append(
                    "分子当前按分组有效记录行数（count）统计，未隐式认定每行对应唯一门店；"
                    "若存在重复采集记录，请先按门店编号去重或改指定明确的覆盖门店数列，以免覆盖率虚高。"
                )
            if nl_hints.second_agg_op == "sum" and nl_hints.second_measure is not None:
                denom_name = _display_field(nl_hints.second_measure, vocabulary)
                risk_warnings.append(
                    f"分母当前按 {denom_name} 求和（sum）汇总；若 {denom_name} 为城市/区域级定额在多行重复出现，"
                    "直接求和会导致分母放大并产出伪覆盖率，请确认该列可逐行加总或先修改方案明确口径。"
                )

        if nl_hints.sort_descending is not None:
            sort_target = nl_hints.sort_column or ("M3" if nl_hints.wants_ratio else "M1")
            if not sort_target.startswith("M"):
                add_binding(sort_target, "sort")
            dir_label = "从高到低降序" if nl_hints.sort_descending else "从低到高升序"
            add_step("sort", "结果排序", f"按 {_display_field(sort_target, vocabulary)} {dir_label}排列")

        if nl_hints.chart_type is not None:
            chart_label = _CHART_LABELS.get(nl_hints.chart_type, nl_hints.chart_type)
            if nl_hints.group_by:
                add_binding(nl_hints.group_by[0], "axis")
            add_step("chart", "图表展示", f"生成{chart_label}展示汇总结果")

        if nl_hints.wants_output:
            add_step("output", "输出节点", "追加输出节点用于审阅结果")

    if not steps:
        add_step("output", "生成受控提案", "按当前已批准结构生成待审阅画布差异提案")

    if vocabulary.protected:
        methodology_notes.append("当前涉及受保护涉人数据来源，全程强制执行部门域隔离、受控保护汇总与小样本抑制。")
    if any(src.source_kind == "excel" for src in sources):
        risk_warnings.append("本地临时文件仅使用已批准列结构规划，原始文件数据零落盘且绝不外发至模型。")
    if any(inp.policy_model_access_level is DatasetModelAccessLevel.NONE for inp in vocabulary.source_access_inputs):
        risk_warnings.append(
            "部分数据来源当前模型访问授权档位为「禁止访问模型（none）」，确认生成提案前需管理员在数据集策略中开启至少「仅结构」档位。"
        )
    risk_warnings.append(
        "确认本方案仅授权生成画布工作副本改动提案（后续仍需审阅差异并手动应用），"
        "绝不替代正式保存、Python 代码签章或高危写入确认。"
    )

    return AnalysisPlanOutline(
        plan_id=plan_id,
        turn_id=turn_id,
        status="pending",
        expires_at=expires_at,
        base_version=base_version,
        plan_revision=plan_revision,
        source_versions=dict(vocabulary.source_versions),
        complexity_reasons=list(complexity_reasons),
        steps=steps,
        sources=sources,
        field_bindings=field_bindings,
        methodology_notes=methodology_notes,
        required_model_access_level=DatasetModelAccessLevel.SCHEMA,
        risk_warnings=risk_warnings,
    )


__all__ = [
    "PendingAnalysisPlan",
    "PlanExecutionSpec",
    "assess_plan_complexity",
    "build_plan_outline",
    "decrypt_plan_spec",
    "encrypt_plan_spec",
    "plan_base_digest",
    "plan_catalog_digest",
    "plan_spec_aad",
    "resolve_fixed_combine_plan",
]
