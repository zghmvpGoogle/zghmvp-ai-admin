"""分析对话的输入快照、字段绑定澄清、复杂方案先确认、四档模型校验和受控回复。只供对话服务调用，不注册为 AI 工具。"""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal, NoReturn, Protocol
from uuid import UUID, uuid4

from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, TextPart, UserPromptPart
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.agent import AiRunDeps
from app.ai.analysis import (
    PROPOSAL_INTENTS,
    QUESTIONS,
    AnalysisTurn,
    Catalog,
    ClarificationPrompt,
    FixedCombinePlan,
    Intent,
    NlPlanHints,
    detect_injection_or_unauthorized_code,
    detect_question_clarification,
    explain_kind,
    parse_field_proposal_request,
    parse_question,
)
from app.ai.comparison import Comparison
from app.ai.metering import classify_analysis_app_error, record_analysis_model_access
from app.ai.protocol import (
    AnalysisAnswer,
    AnalysisClarification,
    AnalysisContextSummary,
    AnalysisFactCitation,
    AnalysisFieldBinding,
    CalculationEvidenceRef,
)
from app.ai.tools.registry import verify_live_ai_session_state
from app.auth.authorization import has_permission_anywhere, refresh_tenant_grants
from app.auth.permissions import ANALYSIS_CANVAS_EXECUTE
from app.auth.tenant_audit import TenantAuditAction, TenantAuditActorType, TenantAuditOutcome, write_tenant_audit
from app.core.config_store import ensure_tenant_config_loaded
from app.core.errors import AppError, ErrorCode
from app.core.secret_box import SecretBox, SecretBoxDecryptError
from app.core.settings import Settings
from app.db.platform.ai import AiModel, AiProvider
from app.db.tenant.ai import AnalysisConversationContext, AnalysisPlanConfirmation, AnalysisProposal
from app.db.tenant.analysis import AnalysisCanvas, DatasetModelAccessLevel
from app.engine.analytics.facts import compare_groups, format_percentage, format_value
from app.modules.ai.schemas import AnalysisChatRequest
from app.modules.analysis import service as analysis_service
from app.modules.analysis.schemas import ProposalBase
from app.modules.analysis.service import (
    AnalysisConversationContextPayload,
    LastPlanSummary,
    PendingAnalysisPlan,
    PendingClarificationState,
    PlanExecutionSpec,
    Vocabulary,
    assess_plan_complexity,
    build_context_summary,
    build_pending_clarification_state,
    build_plan_outline,
    context_base_digest,
    decrypt_conversation_context,
    decrypt_plan_spec,
    draft_candidate_digest,
    encrypt_conversation_context,
    is_followup_question,
    plan_base_digest,
    plan_catalog_digest,
    resolve_fixed_combine_plan,
    resolve_multi_turn_followup,
    validate_context_consistency,
)
from app.tenancy import open_tenant_session

_PLAN_TTL_MINUTES = 15
_ANCHORED_LINE_FIXED_RE = re.compile(r"^(?:把(?:当前|选中)(?:的)?图表)?(?:改为|换成|改成)折线图[？?。！!]*$")
_ANCHORED_SORT_FIXED_RE = re.compile(
    r"^按(?:第一个)?汇总(?:值|指标)(?:从高到低|从大到小|降序)(?:排列|排序)?[？?。！!]*$"
)


@dataclass(frozen=True, slots=True)
class PendingContextWrite:
    """本轮待落库的结构化多轮上下文写入计划（仅含受控字段/算子/版本元数据，严禁原始行/PII/旧汇总值）。"""

    payload: AnalysisConversationContextPayload
    canvas_id: UUID | None
    base_version: int | None
    base_digest: str | None
    catalog_digest: str | None
    source_versions: dict[str, int]
    policy_version: int
    last_plan_id: UUID | None
    last_proposal_id: UUID | None
    turn_count: int
    inherited: bool
    invalidated_reason: str | None = None


async def write_context_audit(
    tenant: AsyncSession,
    *,
    conversation_id: UUID,
    account_id: UUID,
    employee_id: UUID,
    run_id: UUID,
    state: str,
    turn_count: int,
    policy_version: int,
    canvas_id: UUID | None,
    outcome: TenantAuditOutcome,
    failure_code: str | None = None,
) -> None:
    """记录 Q2-07 会话级多轮上下文更新与失效审计事件（零业务原文、零密钥）。"""
    detail: dict[str, str | int] = {
        "conversation_id": str(conversation_id),
        "run_id": str(run_id),
        "state": state,
        "turn_count": turn_count,
        "permission_policy_rev": policy_version,
    }
    if canvas_id is not None:
        detail["canvas_id"] = str(canvas_id)
    if failure_code is not None:
        detail["failure_code"] = failure_code
    await write_tenant_audit(
        tenant,
        action=TenantAuditAction.AI_ANALYSIS_CONTEXT,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=account_id,
        actor_employee_id=employee_id,
        outcome=outcome,
        denied_reason=failure_code,
        target_type="analysis_conversation_context",
        target_id=conversation_id,
        detail=detail,
    )


async def upsert_conversation_context_in_tx(
    tenant: AsyncSession,
    *,
    secret_box: SecretBox,
    tenant_id: UUID,
    conversation_id: UUID,
    account_id: UUID,
    employee_id: UUID,
    run_id: UUID,
    now: datetime,
    write_plan: PendingContextWrite,
) -> AnalysisContextSummary:
    """在同一事务内加密写入会话级结构化多轮上下文，返回脱敏结构展示摘要。"""
    ciphertext = encrypt_conversation_context(
        secret_box,
        write_plan.payload,
        tenant_id=tenant_id,
        conversation_id=conversation_id,
        account_id=account_id,
        employee_id=employee_id,
    )
    row = (
        await tenant.execute(
            select(AnalysisConversationContext)
            .where(AnalysisConversationContext.conversation_id == conversation_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        row = AnalysisConversationContext(
            conversation_id=conversation_id,
            account_id=account_id,
            employee_id=employee_id,
            canvas_id=write_plan.canvas_id,
            base_version=write_plan.base_version,
            base_digest=write_plan.base_digest,
            catalog_digest=write_plan.catalog_digest,
            source_versions=dict(write_plan.source_versions),
            policy_version=write_plan.policy_version,
            context_ciphertext=ciphertext,
            last_run_id=run_id,
            last_plan_id=write_plan.last_plan_id,
            last_proposal_id=write_plan.last_proposal_id,
            turn_count=write_plan.turn_count,
            updated_at=now,
            created_at=now,
        )
        tenant.add(row)
    else:
        row.canvas_id = write_plan.canvas_id
        row.base_version = write_plan.base_version
        row.base_digest = write_plan.base_digest
        row.catalog_digest = write_plan.catalog_digest
        row.source_versions = dict(write_plan.source_versions)
        row.policy_version = write_plan.policy_version
        row.context_ciphertext = ciphertext
        row.last_run_id = run_id
        row.last_plan_id = write_plan.last_plan_id
        row.last_proposal_id = write_plan.last_proposal_id
        row.turn_count = write_plan.turn_count
        row.updated_at = now
    await tenant.flush()
    state = (
        "clarification_pending"
        if write_plan.payload.pending_clarification is not None
        else "plan_pending"
        if write_plan.payload.last_plan is not None and write_plan.payload.last_plan.state == "pending"
        else "active"
    )
    await write_context_audit(
        tenant,
        conversation_id=conversation_id,
        account_id=account_id,
        employee_id=employee_id,
        run_id=run_id,
        state=state,
        turn_count=write_plan.turn_count,
        policy_version=write_plan.policy_version,
        canvas_id=write_plan.canvas_id,
        outcome=TenantAuditOutcome.ALLOWED,
    )
    return build_context_summary(
        write_plan.payload,
        turn_count=write_plan.turn_count,
        inherited=write_plan.inherited,
        invalidated_reason=write_plan.invalidated_reason,
    )


async def _invalidate_context_and_reject(
    tenant: AsyncSession,
    *,
    row: AnalysisConversationContext,
    run_id: UUID,
    live_policy_version: int,
    now: datetime,
    error_code: ErrorCode,
    failure_code: str,
    message: str,
) -> NoReturn:
    """回滚只读事务后在独立短写事务中作废过期/撤权上下文密文并写入拒绝审计，随即抛错阻止基于旧记忆续跑。"""
    conv_id = row.conversation_id
    account_id = row.account_id
    employee_id = row.employee_id
    canvas_id = row.canvas_id
    turn_count = row.turn_count
    await tenant.rollback()
    async with tenant.begin():
        locked = (
            await tenant.execute(
                select(AnalysisConversationContext)
                .where(AnalysisConversationContext.conversation_id == conv_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if locked is not None:
            locked.context_ciphertext = None
            locked.base_digest = None
            locked.catalog_digest = None
            locked.source_versions = {}
            locked.last_plan_id = None
            locked.last_proposal_id = None
            locked.policy_version = live_policy_version
            locked.updated_at = now
        await write_context_audit(
            tenant,
            conversation_id=conv_id,
            account_id=account_id,
            employee_id=employee_id,
            run_id=run_id,
            state="invalidated",
            turn_count=turn_count,
            policy_version=live_policy_version,
            canvas_id=canvas_id,
            outcome=TenantAuditOutcome.DENIED,
            failure_code=failure_code,
        )
    raise AppError(error_code, message, detail={"reason": failure_code})


async def write_plan_audit(
    tenant: AsyncSession,
    *,
    row: AnalysisPlanConfirmation,
    run_id: UUID,
    outcome: TenantAuditOutcome,
    failure_code: str | None = None,
) -> None:
    """记录 Q18 复杂分析方案确认全生命周期审计事件（零明文业务数据、零密钥）。"""
    steps = row.outline_payload.get("steps") if isinstance(row.outline_payload, dict) else None
    step_count = len(steps) if isinstance(steps, list) else 0
    detail: dict[str, str | int] = {
        "plan_id": str(row.id),
        "run_id": str(run_id),
        "conversation_id": str(row.conversation_id),
        "state": row.state,
        "intent": row.intent,
        "step_count": step_count,
        "base_digest": row.base_digest,
        "permission_policy_rev": row.policy_version,
    }
    if row.canvas_id is not None:
        detail["canvas_id"] = str(row.canvas_id)
    if row.proposal_id is not None:
        detail["proposal_id"] = str(row.proposal_id)
    if failure_code is not None:
        detail["failure_code"] = failure_code
    await write_tenant_audit(
        tenant,
        action=TenantAuditAction.AI_ANALYSIS_PLAN,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=row.account_id,
        actor_employee_id=row.employee_id,
        outcome=outcome,
        denied_reason=failure_code,
        target_type="analysis_plan_confirmation",
        target_id=row.id,
        detail=detail,
    )


def _unit_for_operation(operation: str) -> str | None:
    if operation == "distinct_person":
        return "人"
    if operation == "count":
        return "条"
    return None


def _build_fact_citations(
    turn: AnalysisTurn,
    *,
    comparison: Comparison | None,
    aliases: tuple[str, ...],
    groups: tuple[str, ...] | None,
    lineage: CalculationEvidenceRef | None = None,
) -> list[AnalysisFactCitation]:
    """仅依据同次获准运行事实与加密凭据内绑定的当次计算证据构造可核查数值引用，绝不拿当前画布重算。"""
    facts = turn.facts
    if facts is None or facts.suppressed or not facts.items:
        return []
    safe_groups = groups if groups is not None else ("",) * max((item.group for item in facts.items), default=0)
    source_desc = f"节点 {facts.node} · 本次获准运行的全部可见汇总分组"
    limitation = (
        lineage.sample_limitation
        if lineage is not None and lineage.sample_limitation
        else "仅覆盖当前运行者已授权可见分组；受小样本保护抑制或未授权范围未计入。"
    )
    scope_kind = lineage.scope_kind if lineage is not None else "full"
    real_node_id = lineage.node_id if lineage is not None else None
    real_port = lineage.port if lineage is not None else "output"

    def _citation_lineage(
        *,
        numerator: str | None,
        denominator: str | None,
        unit: str | None,
    ) -> CalculationEvidenceRef | None:
        if lineage is None:
            return None
        return lineage.model_copy(
            update={
                "numerator": numerator,
                "denominator": denominator,
                "unit": unit,
                "sample_limitation": limitation,
            }
        )

    if comparison is not None and (comparison.denominator is not None or comparison.share):

        def _resolve_metric(name: str) -> int | None:
            matches = {i for i, alias in enumerate(aliases, 1) if name in (alias, f"M{i}", f"指标{i}")}
            if not matches and name in ("人数", "部门人数", "去重人数", "headcount"):
                matches = {f.metric for f in facts.items if f.operation == "distinct_person"}
            if not matches and name in ("数量", "记录数", "计数"):
                matches = {f.metric for f in facts.items if f.operation == "count"}
            return next(iter(matches)) if len(matches) == 1 else None

        num_idx = _resolve_metric(comparison.numerator)
        den_idx = _resolve_metric(comparison.denominator) if comparison.denominator else None
        if num_idx is not None and (comparison.denominator is None or den_idx not in (None, num_idx)):
            values = {(item.group, item.metric): item.value for item in facts.items}
            indices = range(1, len(safe_groups) + 1)
            series = [values.get((i, num_idx)) for i in indices]
            den_series = [values.get((i, den_idx)) for i in indices] if den_idx else None
            ranked = compare_groups(
                series,
                den_series,
                descending=comparison.descending,
                limit=comparison.limit,
                share=comparison.share,
            )
            num_name = aliases[num_idx - 1] if num_idx <= len(aliases) else f"M{num_idx}"
            den_name = (
                aliases[den_idx - 1]
                if den_idx is not None and den_idx <= len(aliases)
                else f"全部可见分组 {num_name} 合计"
            )
            citations: list[AnalysisFactCitation] = []
            for idx, val, _rank in ranked:
                group_label = safe_groups[idx] or f"第 {idx + 1} 组"
                if comparison.group is not None and group_label != comparison.group:
                    continue
                citations.append(
                    AnalysisFactCitation(
                        node_code=facts.node,
                        node_id=real_node_id,
                        port=real_port,
                        source=source_desc,
                        group_label=group_label,
                        metric_label=f"{num_name}占比" if comparison.share else f"{num_name} / {den_name}",
                        operation="share" if comparison.share else "ratio",
                        value=format_percentage(val),
                        numerator=num_name,
                        denominator=den_name,
                        unit="%",
                        scope_kind=scope_kind,
                        sample_limitation=limitation,
                        calculation_evidence=_citation_lineage(
                            numerator=num_name,
                            denominator=den_name,
                            unit="%",
                        ),
                    )
                )
            if citations:
                return citations

    citations = []
    for item in facts.items:
        has_label = 0 < item.group <= len(safe_groups) and bool(safe_groups[item.group - 1])
        group_label = safe_groups[item.group - 1] if has_label else f"第 {item.group} 组"
        metric_label = aliases[item.metric - 1] if 0 < item.metric <= len(aliases) else f"M{item.metric}"
        unit = _unit_for_operation(item.operation)
        citations.append(
            AnalysisFactCitation(
                node_code=facts.node,
                node_id=real_node_id,
                port=real_port,
                source=source_desc,
                group_label=group_label,
                metric_label=metric_label,
                operation=item.operation,
                value=format_value(item.value),
                numerator=None,
                denominator=None,
                unit=unit,
                scope_kind=scope_kind,
                sample_limitation=limitation,
                calculation_evidence=_citation_lineage(
                    numerator=None,
                    denominator=None,
                    unit=unit,
                ),
            )
        )
    return citations


class _BindingLike(Protocol):
    @property
    def short_code(self) -> str | None: ...
    @property
    def source_node_id(self) -> str | None: ...
    @property
    def dataset_id(self) -> UUID | None: ...
    @property
    def source_kind(self) -> Literal["excel", "file", "derived", "external", "employees", "departments"]: ...
    @property
    def port(self) -> str: ...
    @property
    def field_id(self) -> str: ...
    @property
    def column(self) -> str: ...
    @property
    def label(self) -> str: ...
    @property
    def role(self) -> Literal["dimension", "measure"]: ...


def _candidate_bindings_from_vocabulary(
    bindings: Mapping[str, _BindingLike],
) -> tuple[list[AnalysisFieldBinding], list[AnalysisFieldBinding]]:
    dims: list[AnalysisFieldBinding] = []
    measures: list[AnalysisFieldBinding] = []
    seen: set[tuple[str | None, UUID | None, str]] = set()
    for raw in bindings.values():
        if raw.short_code is None:
            continue
        key = (raw.source_node_id, raw.dataset_id, raw.field_id)
        if key in seen:
            continue
        seen.add(key)
        item = AnalysisFieldBinding(
            source_node_id=raw.source_node_id,
            dataset_id=raw.dataset_id,
            source_kind=raw.source_kind,
            port=raw.port,
            field_id=raw.field_id,
            column=raw.column,
            label=raw.label,
            role=raw.role,
            usage="candidate",
        )
        if item.role == "dimension":
            dims.append(item)
        else:
            measures.append(item)
    return dims, measures


@dataclass(frozen=True, slots=True)
class ManualAdviceReply:
    """手动（仅建议）模式下的纯建议与节点定位回复（绝不生成改图提案、绝不自动执行）。"""

    text: str
    node_id: str | None = None


def _build_manual_mode_advice(
    *,
    question: str,
    parsed_intent: Intent | None,
    catalog: Catalog,
    anchor_node_id: str | None,
    has_explicit_anchor: bool = False,
) -> ManualAdviceReply:
    """针对手动模式下的分析/改图诉求生成可执行手工操作建议与定位，绝不创建提案或自动修改画布。"""
    q = question.strip()
    steps: list[str] = []
    if parsed_intent in {"sql_count", "sql_avg"} or re.search(r"(?i)\bsql\b", q):
        steps.append("从左侧节点面板拖入「SQL 查询」节点并连接至数据源输出端口。")
        steps.append("在节点编辑器中手动编写 SQL 聚合语句并点击预览核验口径与行数。")
    elif parsed_intent in {"python_double", "python_mean"} or re.search(r"(?i)\bpython\b", q):
        steps.append("从左侧节点面板拖入「Python 脚本」节点并连接上游输出。")
        steps.append("在代码编辑器中手工编写转换逻辑并确认安全检查后运行预览。")
    elif parsed_intent in {"formula_double", "formula_null", "formula_length", "formula_year"} or "公式" in q:
        steps.append("从左侧节点面板拖入「公式计算」节点并连接上游输出。")
        steps.append("配置目标列名与计算公式，运行后核验新列值与空值处理结果。")
    elif parsed_intent in {"join", "union", "lookup"} or any(k in q for k in ("关联", "合并", "追加", "查维", "匹配")):
        steps.append("确保两侧输入节点均已挂接并核对连接键字段类型一致。")
        steps.append("从左侧面板拖入「关联 / 追加合并 / 查维」节点，分别连入左右端口并显式指定匹配键与连接方式。")
    else:
        if any(k in q for k in ("去重", "唯一", "重复")):
            steps.append("拖入「去重」节点，显式指定去重键及保留顺序（如按采集时间降序保留最新）。")
        if any(k in q for k in ("筛选", "过滤", "只看", "大于", "小于", "等于", "区间")):
            steps.append("拖入「筛选」或「条件分流」节点，按目标字段与条件拆分或过滤记录。")
        if parsed_intent in {"summary", "bar", "field_summary", "field_bar"} or any(
            k in q for k in ("汇总", "统计", "平均", "均价", "求和", "总额", "占比", "分组", "对比")
        ):
            steps.append("拖入「分组汇总」节点，选择分组维度列与度量聚合方式（如 count / sum / avg）。")
        if parsed_intent == "sort" or any(k in q for k in ("排序", "降序", "升序", "前几", "排名")):
            steps.append("拖入「排序」节点，明确指定排序目标列与升降序方向。")
        if parsed_intent in {"bar", "field_bar", "line"} or any(
            k in q for k in ("图表", "柱状图", "折线图", "饼图", "画")
        ):
            steps.append("在汇总节点后拖入「图表」节点，配置图表类型及横纵轴绑定字段。")
        if any(k in q for k in ("异常", "离群", "预测", "趋势", "分群", "聚类")):
            steps.append("在已清洗或汇总节点后拖入对应的「异常检测 / 时序预测 / 聚类」节点并显式指定度量与时间列。")
        if parsed_intent == "remove" or "删除" in q:
            steps.append("在画布中选中目标节点后使用键盘 Delete / Backspace 或节点操作菜单手动删除。")
        if parsed_intent in {"branch", "output"} or "输出" in q:
            steps.append("拖入「输出」节点连接至当前分支末尾，运行后查看或导出结果。")

    if not steps:
        steps.append("按「数据源 → 清洗/筛选/去重 → 分组汇总 → 图表/输出」顺序在左侧面板拖入所需节点并连线。")
        steps.append("点击节点运行预览核验口径与样本数；如需 AI 生成差异预览提案，请切换至「协作（提案确认）」模式。")

    location_hint = (
        f"参考节点：{anchor_node_id}（可在画布中围绕该节点继续手工连线配置）。"
        if has_explicit_anchor and anchor_node_id
        else (
            "定位提示：可优先围绕提问时选中的画布节点继续手工连线；若未选中具体节点，可点击下方按钮定位建议起点。"
            if anchor_node_id
            else (
                f"当前画布包含 {len(catalog.nodes)} 个已保存节点，可先在画布中选中上游节点再手工连线。"
                if catalog.nodes
                else "当前画布尚无节点，请先从左侧面板拖入已授权的数据集或表格输入节点。"
            )
        )
    )
    lines = [
        "【手动模式（仅建议）】当前处于手动模式，仅提供分析步骤建议与节点定位，不会生成画布改图提案，也不会自动执行或修改画布：",
        *[f"{idx}. {step}" for idx, step in enumerate(steps, 1)],
        location_hint,
    ]
    return ManualAdviceReply(text="\n".join(lines), node_id=anchor_node_id)


@dataclass(frozen=True, slots=True)
class AnalysisChat:
    """分析标签只供本地渲染，既不进入模型上下文，也不进入历史汇总。"""

    turn: AnalysisTurn
    base: ProposalBase | None
    comparison: Comparison | None
    aliases: tuple[str, ...]
    groups: tuple[str, ...] | None
    clarification: AnalysisClarification | None = None
    pending_plan: PendingAnalysisPlan | None = None
    manual_advice: ManualAdviceReply | None = None
    confirmed_plan_id: UUID | None = None
    source_access_inputs: tuple[analysis_service.SourceAccessInput, ...] = ()
    purpose: analysis_service.ModelAccessPurpose = "structure_proposal"
    context_write: PendingContextWrite | None = None
    prior_turn_count: int = 0
    inherited_context: bool = False
    invalidated_context_reason: str | None = None
    prior_context: AnalysisConversationContextPayload | None = None
    lineage: CalculationEvidenceRef | None = None
    project_id: UUID | None = None

    @property
    def question(self) -> str:
        if self.manual_advice is not None:
            return "手动模式分析建议"
        if self.clarification is not None:
            return "请补充分析口径"
        if self.pending_plan is not None:
            return f"待确认分析方案：{QUESTIONS[self.turn.intent]}"
        return QUESTIONS[self.turn.intent]

    def manual_advice_reply(self, run_id: UUID) -> tuple[AnalysisAnswer, list[ModelMessage]]:
        assert self.manual_advice is not None
        text = self.manual_advice.text
        safe_history_text = "【手动模式（仅建议）】已提供手工分析步骤建议与节点定位（未生成改图提案）。"
        answer = AnalysisAnswer(
            run_id=run_id,
            text=text,
            node_code=None,
            node_id=self.manual_advice.node_id,
            suppressed=False,
            status="answered",
            clarification_questions=[],
            effective_model_access_level=DatasetModelAccessLevel.NONE,
            used_model_id=None,
            data_scope_kind="schema_only",
            fact_citations=[],
        )
        return answer, [
            ModelRequest(parts=[UserPromptPart(self.question)]),
            ModelResponse(parts=[TextPart(safe_history_text)]),
        ]

    def clarification_reply(self, run_id: UUID) -> tuple[AnalysisAnswer, list[ModelMessage]]:
        assert self.clarification is not None
        lines = ["需要补充以下分析口径后再生成提案（未调用模型猜测，也未生成伪精确数值）："]
        for idx, q in enumerate(self.clarification.clarification_questions, 1):
            lines.append(f"{idx}. {q}")
        text = "\n".join(lines)
        answer = AnalysisAnswer(
            run_id=run_id,
            text=text,
            node_code=None,
            suppressed=False,
            status="clarification_needed",
            clarification_questions=list(self.clarification.clarification_questions),
            effective_model_access_level=DatasetModelAccessLevel.NONE,
            used_model_id=None,
            fact_citations=[],
        )
        return answer, [
            ModelRequest(parts=[UserPromptPart(self.question)]),
            ModelResponse(parts=[TextPart(text)]),
        ]

    def plan_outline_reply(self, run_id: UUID) -> tuple[AnalysisAnswer, list[ModelMessage]]:
        assert self.pending_plan is not None
        outline = self.pending_plan.outline
        lines = [
            "该请求属于复杂分析计划，按 Q18 规则需先确认方案大纲后再调用模型生成画布改动提案"
            "（当前尚未生成或写入可执行提案）：",
            *[f"{step.step_no}. {step.action_label}：{step.summary}" for step in outline.steps],
        ]
        text = "\n".join(lines)
        safe_history_text = f"已生成 {len(outline.steps)} 步待确认复杂分析方案大纲，等待人工确认后生成提案。"
        answer = AnalysisAnswer(
            run_id=run_id,
            text=text,
            node_code=None,
            suppressed=False,
            status="plan_confirmation_required",
            clarification_questions=[],
            effective_model_access_level=DatasetModelAccessLevel.NONE,
            used_model_id=None,
            fact_citations=[],
        )
        return answer, [
            ModelRequest(parts=[UserPromptPart(self.question)]),
            ModelResponse(parts=[TextPart(safe_history_text)]),
        ]

    async def reply(self, run_id: UUID, output: object) -> tuple[AnalysisAnswer, list[ModelMessage]]:
        if self.manual_advice is not None:
            return self.manual_advice_reply(run_id)
        if self.clarification is not None:
            return self.clarification_reply(run_id)
        if self.pending_plan is not None:
            return self.plan_outline_reply(run_id)
        await self.turn.check()
        facts = self.turn.facts
        row_slice = self.turn.row_slice
        text = self.turn.answer(output, comparison=self.comparison, aliases=self.aliases, groups=self.groups)
        citations = (
            _build_fact_citations(
                self.turn,
                comparison=self.comparison,
                aliases=self.aliases,
                groups=self.groups,
                lineage=self.lineage,
            )
            if self.turn.intent == "facts"
            else []
        )
        effective_level = (
            analysis_service.parse_model_access_level(self.turn.effective_model_access_level)
            if self.turn.effective_model_access_level
            else None
        )
        data_scope_kind: Literal["schema_only", "full", "sample", "detail_slice"]
        if row_slice is not None:
            data_scope_kind = row_slice.scope_kind
        elif facts is not None:
            data_scope_kind = self.lineage.scope_kind if self.lineage is not None else "full"
        else:
            data_scope_kind = "schema_only"
        answer_lineage: CalculationEvidenceRef | None = None
        if self.lineage is not None and (facts is not None or row_slice is not None):
            if row_slice is not None:
                answer_lineage = self.lineage.model_copy(
                    update={
                        "scope_kind": row_slice.scope_kind,
                        "sample_limitation": row_slice.sample_limitation,
                    }
                )
            elif citations and citations[0].calculation_evidence is not None:
                answer_lineage = citations[0].calculation_evidence
            else:
                answer_lineage = self.lineage
        answer = AnalysisAnswer(
            run_id=run_id,
            text=text,
            node_code=facts.node if facts else (row_slice.node if row_slice else None),
            node_id=answer_lineage.node_id if answer_lineage is not None else None,
            suppressed=bool(facts and facts.suppressed),
            status="answered",
            clarification_questions=[],
            effective_model_access_level=effective_level,
            used_model_id=self.turn.used_model_id,
            data_scope_kind=data_scope_kind,
            sample_limitation=(
                row_slice.sample_limitation
                if row_slice is not None
                else (answer_lineage.sample_limitation if answer_lineage is not None else None)
            ),
            calculation_evidence=answer_lineage,
            fact_citations=citations,
        )
        # 分析历史只保存受控意图与结构答复，不留存原问题、工具载荷、模型文本、样本/明细行或旧数值。
        if row_slice is not None:
            safe_reply = "历史对话不保留样本或明细分片，请重新运行节点核查。"
        elif facts is not None:
            safe_reply = "历史汇总不保留数值，请重新运行节点查看。"
        else:
            safe_reply = answer.text
        return answer, [
            ModelRequest(parts=[UserPromptPart(self.question)]),
            ModelResponse(parts=[TextPart(safe_reply)]),
        ]


async def _noop_check() -> None:
    return None


def _build_clarification_chat(
    prompt: ClarificationPrompt,
    *,
    available_dims: list[AnalysisFieldBinding],
    available_measures: list[AnalysisFieldBinding],
    retry_limit: int,
    context_write: PendingContextWrite | None = None,
    prior_turn_count: int = 0,
    inherited_context: bool = False,
    invalidated_context_reason: str | None = None,
    prior_context: AnalysisConversationContextPayload | None = None,
) -> AnalysisChat:
    clarification = AnalysisClarification(
        status="clarification_needed",
        reason_code=prompt.reason_code,
        missing_items=list(prompt.missing_items),
        clarification_questions=list(prompt.questions),
        available_dimensions=available_dims,
        available_measures=available_measures,
    )
    empty_catalog = Catalog(datasets=(), types=(), nodes={}, edges=())
    placeholder_turn = AnalysisTurn(
        "fields",
        empty_catalog,
        None,
        _noop_check,
        retry_limit=retry_limit,
    )
    return AnalysisChat(
        turn=placeholder_turn,
        base=None,
        comparison=None,
        aliases=(),
        groups=(),
        clarification=clarification,
        pending_plan=None,
        confirmed_plan_id=None,
        source_access_inputs=(),
        purpose="structure_proposal",
        context_write=context_write,
        prior_turn_count=prior_turn_count,
        inherited_context=inherited_context,
        invalidated_context_reason=invalidated_context_reason,
        prior_context=prior_context,
    )


async def _reject_preflight_model_access(
    tenant: AsyncSession,
    *,
    deps: AiRunDeps,
    canvas_id: UUID | None,
    source_access_inputs: tuple[analysis_service.SourceAccessInput, ...],
    now: datetime,
    error: AppError,
) -> NoReturn:
    """回滚只读事务并在短写事务中记录调用前档位/权控拦截（零外发），随后抛出原受控错误。"""
    recheck_res, denied_code = classify_analysis_app_error(error, is_fallback=False)
    account_id = deps.tenant_context.account_id
    employee_id = deps.tenant_context.employee_id
    if account_id is not None and employee_id is not None:
        source_ids = [s.source_id for s in source_access_inputs]
        await tenant.rollback()
        async with tenant.begin():
            await record_analysis_model_access(
                tenant,
                run_id=deps.run_id,
                scene="analysis_chat",
                access_scope="analysis_chat",
                canvas_id=canvas_id,
                task_id=None,
                conversation_id=deps.conversation_id,
                account_id=account_id,
                employee_id=employee_id,
                attempt="preflight",
                request_no=0,
                effective_model_access_level="none",
                source_ids=source_ids,
                dispatched_to_provider=False,
                outcome="blocked",
                recheck_result=recheck_res,
                denied_reason=denied_code,
                now=now,
            )
            detail: dict[str, int | str | bool] = {
                "run_id": str(deps.run_id),
                "request_no": 0,
                "attempt": "preflight",
                "payload_bytes": 0,
                "catalog_count": 0,
                "fact_count": 0,
                "group_count": 0,
                "sample_row_count": 0,
                "issue_count": 0,
                "reservation_id": "",
                "status": "blocked",
                "effective_model_access_level": "none",
                "access_scope": "analysis_chat",
                "recheck_result": recheck_res,
                "denied_reason": denied_code,
                "dispatched_to_provider": False,
            }
            if canvas_id is not None:
                detail["canvas_id"] = str(canvas_id)
            await write_tenant_audit(
                tenant,
                action=TenantAuditAction.AI_ANALYSIS_EGRESS,
                actor_type=TenantAuditActorType.ACCOUNT,
                actor_account_id=account_id,
                actor_employee_id=employee_id,
                target_type="ai_run",
                target_id=deps.run_id,
                outcome=TenantAuditOutcome.DENIED,
                denied_reason=denied_code,
                detail=detail,
            )
    raise error


async def _reject_plan_confirmation(
    tenant: AsyncSession,
    *,
    plan_row: AnalysisPlanConfirmation,
    run_id: UUID,
    now: datetime,
    failure_code: str,
    message: str,
    mark_expired: bool = False,
) -> NoReturn:
    """回滚当前只读事务并在独立短写事务中记录过期/拒绝审计，随后抛出 409 冲突错误。"""
    plan_id = plan_row.id
    await tenant.rollback()
    async with tenant.begin():
        locked = (
            await tenant.execute(
                select(AnalysisPlanConfirmation).where(AnalysisPlanConfirmation.id == plan_id).with_for_update()
            )
        ).scalar_one_or_none()
        target = locked if locked is not None else plan_row
        if mark_expired and target.state == "pending":
            target.state = "expired"
            target.decided_at = now
            target.spec_ciphertext = None
        await write_plan_audit(
            tenant,
            row=target,
            run_id=run_id,
            outcome=TenantAuditOutcome.DENIED,
            failure_code=failure_code,
        )
    raise AppError(
        ErrorCode.OBJECT_VERSION_CONFLICT,
        message,
        detail={"reason": failure_code, "plan_id": str(plan_id)},
    )


async def prepare_analysis_chat(
    platform: AsyncSession,
    tenant: AsyncSession,
    *,
    deps: AiRunDeps,
    request: AnalysisChatRequest,
    canvas_id: UUID | None,
    now: datetime,
    secret_box: SecretBox,
    settings: Settings,
    retry_limit: int,
) -> AnalysisChat:
    """流前取得本轮依据，后续复核重新开短会话，不跨模型调用持有数据库连接。"""
    ctx = deps.tenant_context
    fresh = await refresh_tenant_grants(ctx, tenant, platform_session=platform, now=now)

    nl_hints: NlPlanHints | None = None
    fixed_combine: FixedCombinePlan | None = None
    value_literals: dict[str, str | int | float | bool] = {}
    base: ProposalBase | None = None
    anchor: str | None = None
    vocabulary = None
    receipt = None
    source_access_inputs: tuple[analysis_service.SourceAccessInput, ...] = ()
    target_group_ref: str | None = None
    target_measure_ref: str | None = None
    target_operation: str | None = None
    comparison: Comparison | None = None
    confirmed_plan_id: UUID | None = None
    confirmed_plan_base_digest: str | None = None
    confirmed_plan_catalog_digest: str | None = None
    confirmed_plan_source_versions: dict[str, int] | None = None
    prior_turn_count = 0
    prior_context: AnalysisConversationContextPayload | None = None
    inherited_context = False
    invalidated_context_reason: str | None = None
    ctx_row: AnalysisConversationContext | None = None

    if deps.conversation_id is not None and fresh.account_id is not None and fresh.employee_id is not None:
        raw_ctx_row = await tenant.get(AnalysisConversationContext, deps.conversation_id)
        if (
            raw_ctx_row is not None
            and raw_ctx_row.account_id == fresh.account_id
            and raw_ctx_row.employee_id == fresh.employee_id
        ):
            ctx_row = raw_ctx_row
            prior_turn_count = raw_ctx_row.turn_count
            if raw_ctx_row.context_ciphertext is not None:
                try:
                    prior_context = decrypt_conversation_context(
                        secret_box,
                        raw_ctx_row.context_ciphertext,
                        tenant_id=ctx.tenant_id,
                        conversation_id=deps.conversation_id,
                        account_id=fresh.account_id,
                        employee_id=fresh.employee_id,
                    )
                except SecretBoxDecryptError, ValueError:
                    prior_context = None
                    invalidated_context_reason = "context_corrupted"

    if request.work_mode == "manual":
        # Q19 / BL-010 手动（仅建议）模式：严格禁止确认/生成改图提案或自动执行，仅允许只读问答与手工步骤建议+定位。
        if request.confirmed_plan_id is not None:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "当前处于手动（仅建议）模式，不支持确认并生成画布改图提案，请切换至协作模式后再确认。",
                detail={"reason": "manual_mode_proposal_forbidden"},
            )
        if inject_msg := detect_injection_or_unauthorized_code(request.question):
            raise AppError(ErrorCode.VALIDATION_FAILED, inject_msg)

        parsed_manual_intent: Intent | None = None
        parsed_manual_cmp: Comparison | None = None
        try:
            parsed_manual_intent, parsed_manual_cmp = parse_question(request.question)
        except AppError as exc:
            err_reason = exc.detail.get("reason") if isinstance(exc.detail, dict) else None
            if exc.code is ErrorCode.VALIDATION_FAILED and err_reason in {
                "analysis_question_unsupported",
                "analysis_question_filter_clause",
            }:
                parsed_manual_intent = None
                parsed_manual_cmp = None
            else:
                raise

        readonly_manual_ready = parsed_manual_intent in {"graph", "fields", "nodes"} or (
            parsed_manual_intent in {"facts", "sample_inspect", "detail_inspect"} and request.evidence is not None
        )
        if not readonly_manual_ready:
            catalog, _, source_access_inputs = await analysis_service.analysis_snapshot_with_access(
                fresh,
                tenant,
                canvas_id,
                token=None,
                box=secret_box,
                clock=deps.clock,
            )
            anchor_node_id: str | None = None
            has_explicit_anchor = False
            if request.proposal is not None:
                draft_node_ids = [n.id for n in request.proposal.draft.definition.nodes]
                if request.proposal.anchor and request.proposal.anchor in draft_node_ids:
                    anchor_node_id = request.proposal.anchor
                    has_explicit_anchor = True
                elif draft_node_ids:
                    anchor_node_id = draft_node_ids[-1]
            if anchor_node_id is None and canvas_id is not None:
                saved_canvas = await tenant.get(AnalysisCanvas, canvas_id)
                if saved_canvas is not None and isinstance(saved_canvas.definition, dict):
                    raw_nodes = saved_canvas.definition.get("nodes")
                    if isinstance(raw_nodes, list) and raw_nodes:
                        last_node = raw_nodes[-1]
                        if isinstance(last_node, dict) and isinstance(last_node.get("id"), str):
                            anchor_node_id = last_node["id"]
            advice = _build_manual_mode_advice(
                question=request.question,
                parsed_intent=parsed_manual_intent,
                catalog=catalog,
                anchor_node_id=anchor_node_id,
                has_explicit_anchor=has_explicit_anchor,
            )

            async def _noop_manual_check() -> None:
                return None

            placeholder_turn = AnalysisTurn(
                "graph",
                catalog,
                None,
                _noop_manual_check,
                retry_limit=retry_limit,
            )
            return AnalysisChat(
                turn=placeholder_turn,
                base=None,
                comparison=None,
                aliases=(),
                groups=(),
                clarification=None,
                pending_plan=None,
                manual_advice=advice,
                confirmed_plan_id=None,
                source_access_inputs=source_access_inputs,
                purpose="structure_proposal",
                prior_turn_count=prior_turn_count,
                inherited_context=False,
                invalidated_context_reason=invalidated_context_reason,
                prior_context=prior_context,
            )

        assert parsed_manual_intent is not None
        intent = parsed_manual_intent
        comparison = parsed_manual_cmp
        token = request.evidence if intent in ("facts", "sample_inspect", "detail_inspect") else None
        base = None
        catalog, receipt, source_access_inputs = await analysis_service.analysis_snapshot_with_access(
            fresh, tenant, canvas_id, token=token, box=secret_box, clock=deps.clock
        )
        if intent == "facts":
            if not has_permission_anywhere(fresh, ANALYSIS_CANVAS_EXECUTE):
                raise AppError(ErrorCode.PERMISSION_DENIED, "读取汇总需要画布执行权限")
            if receipt is None or receipt.facts is None:
                raise AppError(ErrorCode.VALIDATION_FAILED, "请先运行并选中分组汇总节点")
            purpose = "structure_proposal" if receipt.facts.suppressed else "summary_qa"
        elif intent in ("sample_inspect", "detail_inspect"):
            if not has_permission_anywhere(fresh, ANALYSIS_CANVAS_EXECUTE):
                raise AppError(ErrorCode.PERMISSION_DENIED, "抽样诊断与明细分片核对需要画布执行权限")
            purpose = "sample_inspect" if intent == "sample_inspect" else "detail_analysis"
            required_lvl = analysis_service.required_level_for_purpose(purpose)
            src_cap = analysis_service.source_purpose_ceiling(source_access_inputs, purpose=purpose)
            if not analysis_service.level_allows(src_cap, required_lvl):
                await _reject_preflight_model_access(
                    tenant,
                    deps=deps,
                    canvas_id=canvas_id,
                    source_access_inputs=source_access_inputs,
                    now=now,
                    error=AppError(
                        ErrorCode.PERMISSION_DENIED,
                        (
                            f"当前数据来源与安全保护规则上限为「{analysis_service.model_access_label_zh(src_cap)}」，"
                            f"不支持按「{analysis_service.model_access_label_zh(required_lvl)}」级别发送给模型"
                        ),
                        detail={
                            "reason": "model_access_denied",
                            "denied_reason": "source_purpose_cap_exceeded",
                            "required_level": required_lvl.value,
                            "ceiling_level": src_cap.value,
                        },
                    ),
                )
            tenant_allowed = analysis_service.read_tenant_allowed_model_access_levels(ctx.tenant_id)
            if required_lvl not in tenant_allowed:
                await _reject_preflight_model_access(
                    tenant,
                    deps=deps,
                    canvas_id=canvas_id,
                    source_access_inputs=source_access_inputs,
                    now=now,
                    error=AppError(
                        ErrorCode.PERMISSION_DENIED,
                        f"当前租户未开放「{analysis_service.model_access_label_zh(required_lvl)}」模型数据访问档位，已停止发送",
                        detail={
                            "reason": "model_access_denied",
                            "denied_reason": "tenant_tier_not_allowed",
                            "required_level": required_lvl.value,
                        },
                    ),
                )
            policy_levels = [
                src.policy_model_access_level
                for src in source_access_inputs
                if src.source_kind != "excel" and not src.uses_legacy_object_grants
            ]
            if not source_access_inputs or any(
                not src.has_explicit_policy and src.source_kind != "excel" for src in source_access_inputs
            ):
                policy_cap = DatasetModelAccessLevel.NONE
            elif policy_levels:
                policy_cap = analysis_service.min_model_access_level(*policy_levels)
            else:
                policy_cap = DatasetModelAccessLevel.SCHEMA
            if not analysis_service.level_allows(policy_cap, required_lvl):
                await _reject_preflight_model_access(
                    tenant,
                    deps=deps,
                    canvas_id=canvas_id,
                    source_access_inputs=source_access_inputs,
                    now=now,
                    error=AppError(
                        ErrorCode.PERMISSION_DENIED,
                        (
                            f"当前运行者的数据集策略仅允许「{analysis_service.model_access_label_zh(policy_cap)}」模型访问，"
                            f"不足以承载本次所需的「{analysis_service.model_access_label_zh(required_lvl)}」级别，已停止发送"
                        ),
                        detail={
                            "reason": "model_access_denied",
                            "denied_reason": "policy_tier_insufficient",
                            "required_level": required_lvl.value,
                            "ceiling_level": policy_cap.value,
                        },
                    ),
                )
            if receipt is None or receipt.row_slice is None:
                raise AppError(
                    ErrorCode.VALIDATION_FAILED,
                    "请先运行并选中非汇总明细输出节点后发起抽样诊断或明细分片核对",
                )
        else:
            purpose = "structure_proposal"
    elif request.confirmed_plan_id is not None:
        # 已确认复杂方案续跑：严格校验归属/会话/状态/过期/策略版本/基线摘要/上游版本与可见字段，
        # 且执行规格仅来自服务端认证解密后的持久化方案，绝不采信确认轮次的 question 文本。
        base = request.proposal
        if base is None:
            raise AppError(ErrorCode.VALIDATION_FAILED, "确认分析方案时必须附带当前画布基线")
        if await tenant.scalar(
            select(AnalysisProposal.id).where(
                AnalysisProposal.conversation_id == deps.conversation_id,
                AnalysisProposal.turn_id == base.turn_id,
            )
        ):
            raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "本轮已生成提案，请查看原提案")

        plan_row = await tenant.get(AnalysisPlanConfirmation, request.confirmed_plan_id)
        if (
            plan_row is None
            or plan_row.conversation_id != deps.conversation_id
            or plan_row.account_id != fresh.account_id
            or plan_row.employee_id != fresh.employee_id
        ):
            raise AppError(ErrorCode.NOT_FOUND, "待确认分析方案不存在或无权访问")

        if plan_row.session_id != deps.session_id or plan_row.session_version != deps.session_version:
            await _reject_plan_confirmation(
                tenant,
                plan_row=plan_row,
                run_id=deps.run_id,
                now=now,
                failure_code="plan_session_changed",
                message="当前登录会话已变更，待确认分析方案已失效，请重新规划",
            )

        if plan_row.state == "cancelled":
            await _reject_plan_confirmation(
                tenant,
                plan_row=plan_row,
                run_id=deps.run_id,
                now=now,
                failure_code="plan_cancelled",
                message="该分析方案已取消，请重新发起规划",
            )
        if plan_row.state == "confirmed":
            await _reject_plan_confirmation(
                tenant,
                plan_row=plan_row,
                run_id=deps.run_id,
                now=now,
                failure_code="plan_already_confirmed",
                message="该分析方案已确认并生成提案，请勿重复提交",
            )
        if plan_row.state == "superseded":
            await _reject_plan_confirmation(
                tenant,
                plan_row=plan_row,
                run_id=deps.run_id,
                now=now,
                failure_code="plan_superseded",
                message="该分析方案已被更新的规划替代，请确认最新方案",
            )
        if plan_row.state == "expired" or now >= plan_row.expires_at:
            await _reject_plan_confirmation(
                tenant,
                plan_row=plan_row,
                run_id=deps.run_id,
                now=now,
                failure_code="plan_expired",
                message="待确认分析方案已过期，请重新规划",
                mark_expired=plan_row.state == "pending",
            )
        if plan_row.state != "pending":
            await _reject_plan_confirmation(
                tenant,
                plan_row=plan_row,
                run_id=deps.run_id,
                now=now,
                failure_code="plan_invalid_state",
                message="待确认分析方案状态异常，请重新规划",
            )

        if fresh.grants.policy_version != plan_row.policy_version:
            await _reject_plan_confirmation(
                tenant,
                plan_row=plan_row,
                run_id=deps.run_id,
                now=now,
                failure_code="plan_policy_changed",
                message="当前权限策略已变更，待确认分析方案已失效，请重新规划",
            )

        current_base_digest = plan_base_digest(base)
        if (
            canvas_id != plan_row.canvas_id
            or base.draft.version != plan_row.base_version
            or current_base_digest != plan_row.base_digest
        ):
            await _reject_plan_confirmation(
                tenant,
                plan_row=plan_row,
                run_id=deps.run_id,
                now=now,
                failure_code="plan_base_changed",
                message="画布草稿或正式版本已变更，待确认分析方案已失效，请重新规划",
            )

        try:
            catalog, anchor, vocabulary = await analysis_service.proposal_input(fresh, tenant, canvas_id, base)
        except AppError, KeyError, ValueError:
            await _reject_plan_confirmation(
                tenant,
                plan_row=plan_row,
                run_id=deps.run_id,
                now=now,
                failure_code="plan_source_changed",
                message="上游数据集版本或访问权限已变更，待确认分析方案已失效，请重新规划",
            )

        current_catalog_digest = plan_catalog_digest(catalog, anchor, vocabulary)
        if (
            dict(vocabulary.source_versions) != dict(plan_row.source_versions)
            or current_catalog_digest != plan_row.catalog_digest
        ):
            await _reject_plan_confirmation(
                tenant,
                plan_row=plan_row,
                run_id=deps.run_id,
                now=now,
                failure_code="plan_source_changed",
                message="上游数据集版本或可见字段已变更，待确认分析方案已失效，请重新规划",
            )

        if plan_row.spec_ciphertext is None:
            await _reject_plan_confirmation(
                tenant,
                plan_row=plan_row,
                run_id=deps.run_id,
                now=now,
                failure_code="plan_spec_missing",
                message="待确认分析方案规格已失效，请重新规划",
            )
        try:
            assert deps.conversation_id is not None
            spec = decrypt_plan_spec(
                secret_box,
                plan_row.spec_ciphertext,
                tenant_id=ctx.tenant_id,
                conversation_id=deps.conversation_id,
                plan_id=plan_row.id,
            )
        except SecretBoxDecryptError, ValueError:
            await _reject_plan_confirmation(
                tenant,
                plan_row=plan_row,
                run_id=deps.run_id,
                now=now,
                failure_code="plan_spec_invalid",
                message="待确认分析方案校验失败，请重新规划",
            )

        intent = spec.intent
        nl_hints = spec.nl_hints
        fixed_combine = spec.fixed_combine
        value_literals = dict(spec.value_literals)
        target_group_ref = spec.target_group_ref
        target_measure_ref = spec.target_measure_ref
        target_operation = spec.target_operation
        source_access_inputs = vocabulary.source_access_inputs
        purpose: analysis_service.ModelAccessPurpose = "structure_proposal"
        token = None
        confirmed_plan_id = plan_row.id
        confirmed_plan_base_digest = current_base_digest
        confirmed_plan_catalog_digest = current_catalog_digest
        confirmed_plan_source_versions = dict(vocabulary.source_versions)
        inherited_context = prior_turn_count > 0
    else:
        # 0. 先拦截 SQL/Python 注入、越权代码执行或试图绕过签章/保护的指令（不干扰既有合法「起草 SQL/Python/公式」）
        if inject_msg := detect_injection_or_unauthorized_code(request.question):
            raise AppError(ErrorCode.VALIDATION_FAILED, inject_msg)

        # 0.5 检查当前会话是否存在有效多轮上下文，并区分澄清续接/增量追问 vs 独立新问
        followup_resolved = False
        anchor_node = (
            next((n for n in request.proposal.draft.definition.nodes if n.id == request.proposal.anchor), None)
            if request.proposal is not None
            else None
        )
        skip_followup_for_anchored_fixed = (
            anchor_node is not None
            and anchor_node.type == "chart"
            and bool(_ANCHORED_LINE_FIXED_RE.fullmatch(request.question.strip()))
        ) or (
            anchor_node is not None
            and anchor_node.type == "aggregate"
            and bool(_ANCHORED_SORT_FIXED_RE.fullmatch(request.question.strip()))
        )

        if (
            not skip_followup_for_anchored_fixed
            and prior_context is not None
            and ctx_row is not None
            and is_followup_question(request.question, context=prior_context)
        ):
            base = request.proposal
            if base is None:
                raise AppError(ErrorCode.VALIDATION_FAILED, "多轮追问或口径补全需要附带当前画布基线，请先选择数据源。")
            if await tenant.scalar(
                select(AnalysisProposal.id).where(
                    AnalysisProposal.conversation_id == deps.conversation_id,
                    AnalysisProposal.turn_id == base.turn_id,
                )
            ):
                raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "本轮已生成提案，请查看原提案")
            try:
                catalog, anchor, vocabulary = await analysis_service.proposal_input(fresh, tenant, canvas_id, base)
            except AppError as exc:
                if exc.code in {ErrorCode.PERMISSION_DENIED, ErrorCode.NOT_FOUND}:
                    await _invalidate_context_and_reject(
                        tenant,
                        row=ctx_row,
                        run_id=deps.run_id,
                        live_policy_version=fresh.grants.policy_version,
                        now=now,
                        error_code=ErrorCode.PERMISSION_DENIED,
                        failure_code="context_dataset_revoked",
                        message="上一轮分析依赖的数据集访问权限已撤销或不可用，历史对话上下文已自动作废，请重新发起分析。",
                    )
                if exc.code == ErrorCode.OBJECT_VERSION_CONFLICT:
                    await _invalidate_context_and_reject(
                        tenant,
                        row=ctx_row,
                        run_id=deps.run_id,
                        live_policy_version=fresh.grants.policy_version,
                        now=now,
                        error_code=ErrorCode.OBJECT_VERSION_CONFLICT,
                        failure_code="context_source_version_changed",
                        message="上一轮分析依赖的数据集版本或字段策略已更新，历史对话上下文已自动作废，请重新打开画布后发起分析。",
                    )
                raise
            except KeyError, ValueError:
                raise AppError(ErrorCode.VALIDATION_FAILED, "请检查当前草稿") from None

            live_base_digest = context_base_digest(base)
            live_catalog_digest = plan_catalog_digest(catalog, anchor, vocabulary)
            accepted_candidate_digest = (
                prior_context.last_proposal.candidate_digest if prior_context.last_proposal is not None else None
            )
            val_result = validate_context_consistency(
                context=prior_context,
                stored_canvas_id=ctx_row.canvas_id,
                live_canvas_id=canvas_id,
                stored_base_version=ctx_row.base_version,
                live_base_version=base.draft.version,
                stored_base_digest=ctx_row.base_digest,
                live_base_digest=live_base_digest,
                accepted_proposal_candidate_digest=accepted_candidate_digest,
                live_draft_plan_digest=draft_candidate_digest(base),
                stored_source_versions=ctx_row.source_versions,
                live_source_versions=vocabulary.source_versions,
                stored_policy_version=ctx_row.policy_version,
                live_policy_version=fresh.grants.policy_version,
                live_vocabulary=vocabulary,
            )
            if val_result.status == "revoked_field":
                await _invalidate_context_and_reject(
                    tenant,
                    row=ctx_row,
                    run_id=deps.run_id,
                    live_policy_version=fresh.grants.policy_version,
                    now=now,
                    error_code=ErrorCode.PERMISSION_DENIED,
                    failure_code="context_field_revoked",
                    message="上一轮分析依赖的数据集或字段权限已变更或被隐藏，历史对话上下文已自动作废，请基于当前可见字段重新发起分析。",
                )
            if val_result.status == "baseline_drifted":
                await _invalidate_context_and_reject(
                    tenant,
                    row=ctx_row,
                    run_id=deps.run_id,
                    live_policy_version=fresh.grants.policy_version,
                    now=now,
                    error_code=ErrorCode.OBJECT_VERSION_CONFLICT,
                    failure_code="context_baseline_drifted",
                    message=f"{val_result.detail}，历史对话上下文已自动作废，请基于当前画布重新发起分析。",
                )

            followup = resolve_multi_turn_followup(
                request.question,
                context=prior_context,
                vocabulary=vocabulary,
                catalog=catalog,
            )
            if followup.handled:
                if followup.clarification is not None:
                    available_dims, available_measures = _candidate_bindings_from_vocabulary(vocabulary.bindings)
                    next_pending: PendingClarificationState | None = (
                        followup.updated_pending_clarification
                        if followup.updated_pending_clarification is not None
                        else prior_context.pending_clarification
                    )
                    next_payload = AnalysisConversationContextPayload(
                        active_spec=prior_context.active_spec,
                        pending_clarification=next_pending,
                        last_plan=prior_context.last_plan,
                        last_proposal=prior_context.last_proposal,
                        bound_sources=dict(vocabulary.source_versions),
                    )
                    return _build_clarification_chat(
                        followup.clarification,
                        available_dims=available_dims,
                        available_measures=available_measures,
                        retry_limit=retry_limit,
                        context_write=PendingContextWrite(
                            payload=next_payload,
                            canvas_id=canvas_id,
                            base_version=base.draft.version,
                            base_digest=live_base_digest,
                            catalog_digest=live_catalog_digest,
                            source_versions=dict(vocabulary.source_versions),
                            policy_version=fresh.grants.policy_version,
                            last_plan_id=ctx_row.last_plan_id,
                            last_proposal_id=ctx_row.last_proposal_id,
                            turn_count=prior_turn_count + 1,
                            inherited=True,
                        ),
                        prior_turn_count=prior_turn_count,
                        inherited_context=True,
                        prior_context=prior_context,
                    )
                assert followup.hints is not None
                intent = "nl_proposal"
                field_spec = None
                token = None
                nl_hints = followup.hints
                value_literals = dict(followup.value_literals)
                inherited_context = True
                followup_resolved = True

        def _make_clarification_write(
            prompt: ClarificationPrompt,
            *,
            clar_base: ProposalBase | None,
            clar_catalog: Catalog | None,
            clar_anchor: str | None,
            clar_vocab: Vocabulary | None,
        ) -> PendingContextWrite:
            pending_state = build_pending_clarification_state(
                question=request.question,
                reason_code=prompt.reason_code,
                missing_items=prompt.missing_items,
                vocabulary=clar_vocab,
            )
            src_versions = dict(clar_vocab.source_versions) if clar_vocab is not None else {}
            payload = AnalysisConversationContextPayload(
                active_spec=None,
                pending_clarification=pending_state,
                last_plan=None,
                last_proposal=None,
                bound_sources=src_versions,
            )
            return PendingContextWrite(
                payload=payload,
                canvas_id=canvas_id,
                base_version=clar_base.draft.version if clar_base is not None else None,
                base_digest=context_base_digest(clar_base),
                catalog_digest=(
                    plan_catalog_digest(clar_catalog, clar_anchor, clar_vocab)
                    if clar_catalog is not None and clar_vocab is not None
                    else None
                ),
                source_versions=src_versions,
                policy_version=fresh.grants.policy_version,
                last_plan_id=None,
                last_proposal_id=None,
                turn_count=prior_turn_count + 1,
                inherited=False,
                invalidated_reason=invalidated_context_reason,
            )

        if not followup_resolved:
            # 先识别缺失业务维度、分母（如门店覆盖率缺分母）、时间口径或跨表匹配关系的提问，零模型调用直接澄清。
            if question_clarification := detect_question_clarification(request.question):
                available_dims: list[AnalysisFieldBinding] = []
                available_measures: list[AnalysisFieldBinding] = []
                clar_catalog: Catalog | None = None
                clar_anchor: str | None = None
                clar_vocab = None
                if request.proposal is not None:
                    try:
                        clar_catalog, clar_anchor, clar_vocab = await analysis_service.proposal_input(
                            fresh, tenant, canvas_id, request.proposal
                        )
                    except KeyError, ValueError:
                        raise AppError(ErrorCode.VALIDATION_FAILED, "请检查当前草稿") from None
                    available_dims, available_measures = _candidate_bindings_from_vocabulary(clar_vocab.bindings)
                else:
                    # 确认用户至少具备访问当前分析会话的基础权限
                    await analysis_service.analysis_snapshot(fresh, tenant, canvas_id)
                return _build_clarification_chat(
                    question_clarification,
                    available_dims=available_dims,
                    available_measures=available_measures,
                    retry_limit=retry_limit,
                    context_write=_make_clarification_write(
                        question_clarification,
                        clar_base=request.proposal,
                        clar_catalog=clar_catalog,
                        clar_anchor=clar_anchor,
                        clar_vocab=clar_vocab,
                    ),
                    prior_turn_count=prior_turn_count,
                    invalidated_context_reason=invalidated_context_reason,
                    prior_context=prior_context,
                )

            legacy_intent_error: AppError | None = None
            parsed_intent: Intent | None = None
            try:
                parsed_intent, comparison = parse_question(request.question)
            except AppError as exc:
                legacy_intent_error = exc

            if parsed_intent is not None:
                # 当用户未传汇总凭据且处于可编辑画布协作态发起「对比 A 和 B 的均价」类提问时，
                # 不应被既有 facts 对比正则误吞而报缺凭据，应转入受控自然语言条件提案路径。
                if (
                    parsed_intent == "facts"
                    and comparison is not None
                    and request.evidence is None
                    and request.proposal is not None
                    and any(k in request.question for k in ("对比", "比较"))
                ):
                    intent = "nl_proposal"
                    comparison = None
                    field_spec = None
                else:
                    intent = parsed_intent
                    field_spec = (
                        parse_field_proposal_request(request.question)
                        if intent in {"field_summary", "field_bar"}
                        else None
                    )
            elif request.proposal is not None:
                # 协作编辑态：未命中固定句式时进入受控自然语言条件提案解析（经核准模型网关与批准代号协议）
                intent = "nl_proposal"
                field_spec = None
            else:
                assert legacy_intent_error is not None
                raise legacy_intent_error

            token = request.evidence if intent in ("facts", "sample_inspect", "detail_inspect") else None

        if intent in PROPOSAL_INTENTS:
            if not followup_resolved:
                base = request.proposal
                if not base:
                    raise AppError(ErrorCode.VALIDATION_FAILED, "请先选择提案数据集或已配置的本地文件节点")
                if await tenant.scalar(
                    select(AnalysisProposal.id).where(
                        AnalysisProposal.conversation_id == deps.conversation_id,
                        AnalysisProposal.turn_id == base.turn_id,
                    )
                ):
                    raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "本轮已生成提案，请查看原提案")
                try:
                    catalog, anchor, vocabulary = await analysis_service.proposal_input(
                        fresh,
                        tenant,
                        canvas_id,
                        base,
                        allow_broken_anchor_code=(intent in ("sql_fix", "python_fix", "formula_fix")),
                    )
                except KeyError, ValueError:
                    raise AppError(ErrorCode.VALIDATION_FAILED, "请检查当前草稿") from None
                if prior_context is not None and ctx_row is not None and invalidated_context_reason is None:
                    standalone_check = validate_context_consistency(
                        context=prior_context,
                        stored_canvas_id=ctx_row.canvas_id,
                        live_canvas_id=canvas_id,
                        stored_base_version=ctx_row.base_version,
                        live_base_version=base.draft.version,
                        stored_base_digest=ctx_row.base_digest,
                        live_base_digest=context_base_digest(base),
                        accepted_proposal_candidate_digest=(
                            prior_context.last_proposal.candidate_digest
                            if prior_context.last_proposal is not None
                            else None
                        ),
                        live_draft_plan_digest=draft_candidate_digest(base),
                        stored_source_versions=ctx_row.source_versions,
                        live_source_versions=vocabulary.source_versions,
                        stored_policy_version=ctx_row.policy_version,
                        live_policy_version=fresh.grants.policy_version,
                        live_vocabulary=vocabulary,
                    )
                    if standalone_check.status != "valid":
                        invalidated_context_reason = standalone_check.status
                if intent == "nl_proposal":
                    nl_resolution = analysis_service.analyze_nl_proposal_question(
                        request.question,
                        vocabulary=vocabulary,
                        catalog=catalog,
                    )
                    if nl_resolution.clarification is not None:
                        available_dims, available_measures = _candidate_bindings_from_vocabulary(vocabulary.bindings)
                        return _build_clarification_chat(
                            nl_resolution.clarification,
                            available_dims=available_dims,
                            available_measures=available_measures,
                            retry_limit=retry_limit,
                            context_write=_make_clarification_write(
                                nl_resolution.clarification,
                                clar_base=base,
                                clar_catalog=catalog,
                                clar_anchor=anchor,
                                clar_vocab=vocabulary,
                            ),
                            prior_turn_count=prior_turn_count,
                            invalidated_context_reason=invalidated_context_reason,
                            prior_context=prior_context,
                        )
                    assert nl_resolution.hints is not None
                    nl_hints = nl_resolution.hints
                    value_literals = dict(nl_resolution.value_literals)
                if intent in {"summary", "bar"} and not vocabulary.department_ref:
                    raise AppError(
                        ErrorCode.VALIDATION_FAILED,
                        "当前数据集没有可确认的部门维度，请改在画布中按实际业务维度手动添加分组汇总，或选择包含部门维度的数据集。",
                    )
                if intent in {"field_summary", "field_bar"}:
                    if field_spec is None:
                        raise AppError(
                            ErrorCode.VALIDATION_FAILED, "未能解析业务字段绑定请求，请明确分组维度与统计方式"
                        )
                    group_ref, measure_ref, field_clarification = analysis_service.resolve_requested_field_bindings(
                        vocabulary,
                        group_field=field_spec.group_field,
                        measure_field=field_spec.measure_field,
                        operation=field_spec.operation,
                    )
                    if field_clarification is not None:
                        available_dims, available_measures = _candidate_bindings_from_vocabulary(vocabulary.bindings)
                        return _build_clarification_chat(
                            field_clarification,
                            available_dims=available_dims,
                            available_measures=available_measures,
                            retry_limit=retry_limit,
                            context_write=_make_clarification_write(
                                field_clarification,
                                clar_base=base,
                                clar_catalog=catalog,
                                clar_anchor=anchor,
                                clar_vocab=vocabulary,
                            ),
                            prior_turn_count=prior_turn_count,
                            invalidated_context_reason=invalidated_context_reason,
                            prior_context=prior_context,
                        )
                    target_group_ref = group_ref
                    target_measure_ref = measure_ref
                    target_operation = field_spec.operation
                if intent in {"join", "union", "lookup"}:
                    fixed_combine, combine_clarification = resolve_fixed_combine_plan(
                        intent,  # type: ignore[arg-type]
                        base=base,
                        catalog=catalog,
                        vocabulary=vocabulary,
                    )
                    if combine_clarification is not None:
                        available_dims, available_measures = _candidate_bindings_from_vocabulary(vocabulary.bindings)
                        return _build_clarification_chat(
                            combine_clarification,
                            available_dims=available_dims,
                            available_measures=available_measures,
                            retry_limit=retry_limit,
                            context_write=_make_clarification_write(
                                combine_clarification,
                                clar_base=base,
                                clar_catalog=catalog,
                                clar_anchor=anchor,
                                clar_vocab=vocabulary,
                            ),
                            prior_turn_count=prior_turn_count,
                            invalidated_context_reason=invalidated_context_reason,
                            prior_context=prior_context,
                        )

            assert base is not None
            assert vocabulary is not None
            # Q18：复杂分析任务默认先返回结构化方案大纲，不调用模型、不写入可执行提案，待人工确认后再执行。
            complexity_reasons = assess_plan_complexity(
                intent,
                nl_hints=nl_hints,
                catalog=catalog,
                vocabulary=vocabulary,
            )
            if complexity_reasons:
                if await tenant.scalar(
                    select(AnalysisPlanConfirmation.id).where(
                        AnalysisPlanConfirmation.conversation_id == deps.conversation_id,
                        AnalysisPlanConfirmation.turn_id == base.turn_id,
                    )
                ):
                    raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "本轮已生成待确认分析方案，请确认或取消原方案")
                plan_id = uuid4()
                expires_at = now + timedelta(minutes=_PLAN_TTL_MINUTES)
                outline = build_plan_outline(
                    plan_id=plan_id,
                    turn_id=base.turn_id,
                    expires_at=expires_at,
                    base_version=base.draft.version,
                    plan_revision=base.revision,
                    intent=intent,
                    complexity_reasons=complexity_reasons,
                    nl_hints=nl_hints,
                    fixed_combine=fixed_combine,
                    value_literals=value_literals,
                    catalog=catalog,
                    vocabulary=vocabulary,
                )
                spec = PlanExecutionSpec(
                    intent=intent,
                    nl_hints=nl_hints,
                    fixed_combine=fixed_combine,
                    value_literals=dict(value_literals),
                    target_group_ref=target_group_ref,
                    target_measure_ref=target_measure_ref,
                    target_operation=target_operation,  # type: ignore[arg-type]
                )
                pending_base_digest = plan_base_digest(base)
                pending_catalog_digest = plan_catalog_digest(catalog, anchor, vocabulary)
                pending_plan = PendingAnalysisPlan(
                    plan_id=plan_id,
                    outline=outline,
                    base=base,
                    base_digest=pending_base_digest,
                    catalog_digest=pending_catalog_digest,
                    source_versions=dict(vocabulary.source_versions),
                    policy_version=fresh.grants.policy_version,
                    intent=intent,
                    spec=spec,
                    expires_at=expires_at,
                )
                placeholder_turn = AnalysisTurn(
                    intent,
                    catalog,
                    None,
                    _noop_check,
                    retry_limit=retry_limit,
                )
                # 待确认方案阶段保留上轮已确认 active_spec 与待澄清缺口，仅记录最新 pending plan 引用
                preserved_active = (
                    prior_context.active_spec
                    if (prior_context is not None and invalidated_context_reason is None)
                    else None
                )
                preserved_clar = (
                    prior_context.pending_clarification
                    if (prior_context is not None and invalidated_context_reason is None)
                    else None
                )
                preserved_prop = (
                    prior_context.last_proposal
                    if (prior_context is not None and invalidated_context_reason is None)
                    else None
                )
                plan_ctx_payload = AnalysisConversationContextPayload(
                    active_spec=preserved_active,
                    pending_clarification=preserved_clar,
                    last_plan=LastPlanSummary(
                        plan_id=plan_id,
                        state="pending",
                        step_labels=tuple(step.action_label for step in outline.steps),
                    ),
                    last_proposal=preserved_prop,
                    bound_sources=dict(vocabulary.source_versions),
                )
                return AnalysisChat(
                    turn=placeholder_turn,
                    base=None,
                    comparison=None,
                    aliases=(),
                    groups=(),
                    clarification=None,
                    pending_plan=pending_plan,
                    confirmed_plan_id=None,
                    source_access_inputs=vocabulary.source_access_inputs,
                    purpose="structure_proposal",
                    context_write=PendingContextWrite(
                        payload=plan_ctx_payload,
                        canvas_id=canvas_id,
                        base_version=base.draft.version,
                        base_digest=context_base_digest(base),
                        catalog_digest=pending_catalog_digest,
                        source_versions=dict(vocabulary.source_versions),
                        policy_version=fresh.grants.policy_version,
                        last_plan_id=plan_id,
                        last_proposal_id=ctx_row.last_proposal_id if ctx_row is not None else None,
                        turn_count=prior_turn_count + 1,
                        inherited=inherited_context,
                        invalidated_reason=invalidated_context_reason,
                    ),
                    prior_turn_count=prior_turn_count,
                    inherited_context=inherited_context,
                    invalidated_context_reason=invalidated_context_reason,
                    prior_context=prior_context,
                )

            source_access_inputs = vocabulary.source_access_inputs
            purpose = "structure_proposal"
        else:
            explain_base: ProposalBase | None = None
            explain_vocab: Vocabulary | None = None
            if explain_kind(intent) is not None and canvas_id is None and request.proposal is not None:
                explain_base = request.proposal
                try:
                    catalog, anchor, explain_vocab = await analysis_service.proposal_input(
                        fresh,
                        tenant,
                        canvas_id,
                        explain_base,
                        allow_broken_anchor_code=True,
                    )
                except KeyError, ValueError:
                    raise AppError(ErrorCode.VALIDATION_FAILED, "请检查当前草稿") from None
                receipt = None
                source_access_inputs = explain_vocab.source_access_inputs
                purpose = "structure_proposal"
            else:
                catalog, receipt, source_access_inputs = await analysis_service.analysis_snapshot_with_access(
                    fresh, tenant, canvas_id, token=token, box=secret_box, clock=deps.clock
                )
            if intent == "facts":
                if not has_permission_anywhere(fresh, ANALYSIS_CANVAS_EXECUTE):
                    raise AppError(ErrorCode.PERMISSION_DENIED, "读取汇总需要画布执行权限")
                if receipt is None or receipt.facts is None:
                    raise AppError(ErrorCode.VALIDATION_FAILED, "请先运行并选中分组汇总节点")
                # 已触发小样本保护的汇总不含可外发数值（items 为空），仅传受保护状态，按 schema 级核验。
                purpose = "structure_proposal" if receipt.facts.suppressed else "summary_qa"
            elif intent in ("sample_inspect", "detail_inspect"):
                if not has_permission_anywhere(fresh, ANALYSIS_CANVAS_EXECUTE):
                    raise AppError(ErrorCode.PERMISSION_DENIED, "抽样诊断与明细分片核对需要画布执行权限")
                purpose = "sample_inspect" if intent == "sample_inspect" else "detail_analysis"
                required_lvl = analysis_service.required_level_for_purpose(purpose)
                # 先执行来源保护与策略档位预检：涉人来源、临时 Excel、策略仅汇总或租户缺口子集一律立即 403 阻断
                src_cap = analysis_service.source_purpose_ceiling(source_access_inputs, purpose=purpose)
                if not analysis_service.level_allows(src_cap, required_lvl):
                    await _reject_preflight_model_access(
                        tenant,
                        deps=deps,
                        canvas_id=canvas_id,
                        source_access_inputs=source_access_inputs,
                        now=now,
                        error=AppError(
                            ErrorCode.PERMISSION_DENIED,
                            (
                                f"当前数据来源与安全保护规则上限为「{analysis_service.model_access_label_zh(src_cap)}」，"
                                f"不支持按「{analysis_service.model_access_label_zh(required_lvl)}」级别发送给模型"
                            ),
                            detail={
                                "reason": "model_access_denied",
                                "denied_reason": "source_purpose_cap_exceeded",
                                "required_level": required_lvl.value,
                                "ceiling_level": src_cap.value,
                            },
                        ),
                    )
                tenant_allowed = analysis_service.read_tenant_allowed_model_access_levels(ctx.tenant_id)
                if required_lvl not in tenant_allowed:
                    await _reject_preflight_model_access(
                        tenant,
                        deps=deps,
                        canvas_id=canvas_id,
                        source_access_inputs=source_access_inputs,
                        now=now,
                        error=AppError(
                            ErrorCode.PERMISSION_DENIED,
                            f"当前租户未开放「{analysis_service.model_access_label_zh(required_lvl)}」模型数据访问档位，已停止发送",
                            detail={
                                "reason": "model_access_denied",
                                "denied_reason": "tenant_tier_not_allowed",
                                "required_level": required_lvl.value,
                            },
                        ),
                    )
                policy_levels = [
                    src.policy_model_access_level
                    for src in source_access_inputs
                    if src.source_kind != "excel" and not src.uses_legacy_object_grants
                ]
                if not source_access_inputs or any(
                    not src.has_explicit_policy and src.source_kind != "excel" for src in source_access_inputs
                ):
                    policy_cap = DatasetModelAccessLevel.NONE
                elif policy_levels:
                    policy_cap = analysis_service.min_model_access_level(*policy_levels)
                else:
                    policy_cap = DatasetModelAccessLevel.SCHEMA
                if not analysis_service.level_allows(policy_cap, required_lvl):
                    await _reject_preflight_model_access(
                        tenant,
                        deps=deps,
                        canvas_id=canvas_id,
                        source_access_inputs=source_access_inputs,
                        now=now,
                        error=AppError(
                            ErrorCode.PERMISSION_DENIED,
                            (
                                f"当前运行者的数据集策略仅允许「{analysis_service.model_access_label_zh(policy_cap)}」模型访问，"
                                f"不足以承载本次所需的「{analysis_service.model_access_label_zh(required_lvl)}」级别，已停止发送"
                            ),
                            detail={
                                "reason": "model_access_denied",
                                "denied_reason": "policy_tier_insufficient",
                                "required_level": required_lvl.value,
                                "ceiling_level": policy_cap.value,
                            },
                        ),
                    )
                if receipt is None or receipt.row_slice is None:
                    raise AppError(
                        ErrorCode.VALIDATION_FAILED,
                        "请先运行并选中非汇总明细输出节点后发起抽样诊断或明细分片核对",
                    )
            else:
                purpose = "structure_proposal"

    row_slice_ev = None
    row_slice_labels: dict[str, str] = {}
    if intent in ("sample_inspect", "detail_inspect") and receipt is not None:
        row_slice_ev, row_slice_labels = await analysis_service.build_row_slice_evidence_from_receipt(
            fresh,
            tenant,
            canvas_id,
            receipt,
            tier="sample" if intent == "sample_inspect" else "detail",
        )

    policy_version = fresh.grants.policy_version

    async def recheck() -> None:
        await verify_live_ai_session_state(deps)
        check_now = deps.clock()
        async with (
            deps.platform_session_factory() as ps,
            open_tenant_session(ctx.tenant_id, platform_session=ps, engine_pool=deps.engine_pool, now=check_now) as ts,
        ):
            await ensure_tenant_config_loaded(ctx.tenant_id, tenant_session=ts, platform_session=ps)
            current = await refresh_tenant_grants(ctx, ts, platform_session=ps, now=check_now)
            if base is not None:
                latest = await analysis_service.proposal_input(current, ts, canvas_id, base)
                changed = latest != (catalog, anchor, vocabulary) or current.grants.policy_version != policy_version
                if not changed and confirmed_plan_id is not None:
                    live_plan = await ts.get(AnalysisPlanConfirmation, confirmed_plan_id)
                    if (
                        live_plan is None
                        or live_plan.state != "pending"
                        or check_now >= live_plan.expires_at
                        or live_plan.session_id != deps.session_id
                        or live_plan.session_version != deps.session_version
                        or live_plan.policy_version != current.grants.policy_version
                        or live_plan.base_digest != confirmed_plan_base_digest
                        or live_plan.catalog_digest != confirmed_plan_catalog_digest
                        or dict(live_plan.source_versions) != confirmed_plan_source_versions
                    ):
                        changed = True
            elif explain_kind(intent) is not None and canvas_id is None and request.proposal is not None:
                latest_explain = await analysis_service.proposal_input(current, ts, canvas_id, request.proposal)
                changed = latest_explain[0] != catalog or current.grants.policy_version != policy_version
            else:
                snapshot = await analysis_service.analysis_snapshot(
                    current, ts, canvas_id, token=token, box=secret_box, clock=deps.clock
                )
                changed = snapshot != (catalog, receipt)
            if changed:
                raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "画布、权限或待确认方案已变更")

    async def authorize_target(
        model_id: UUID,
        model_name: str,
        provider_code: str,
        is_backup: bool,
    ) -> tuple[str, UUID]:
        # 主备每次外发前实时重取当前运行者权限与数据集策略，重新判定四档访问交集。
        async with (
            deps.platform_session_factory() as ps,
            open_tenant_session(
                ctx.tenant_id, platform_session=ps, engine_pool=deps.engine_pool, now=deps.clock()
            ) as ts,
        ):
            target_row = (
                await ps.execute(
                    select(AiModel, AiProvider)
                    .join(AiProvider, AiProvider.provider_code == AiModel.provider_code)
                    .where(AiModel.id == model_id)
                    .execution_options(populate_existing=True)
                )
            ).one_or_none()
            if target_row is None or not target_row[0].enabled or not target_row[1].enabled:
                raise AppError(
                    ErrorCode.PERMISSION_DENIED,
                    "目标分析模型或供应商已停用，已停止本次发送",
                    detail={
                        "reason": "fallback_model_not_authorized" if is_backup else "model_access_denied",
                        "denied_reason": "model_disabled",
                        "model_id": str(model_id),
                    },
                )
            await ensure_tenant_config_loaded(ctx.tenant_id, tenant_session=ts, platform_session=ps)
            current = await refresh_tenant_grants(ctx, ts, platform_session=ps, now=deps.clock())
            if base is not None:
                _, _, live_vocab = await analysis_service.proposal_input(current, ts, canvas_id, base)
                live_sources = live_vocab.source_access_inputs
            elif explain_kind(intent) is not None and canvas_id is None and request.proposal is not None:
                _, _, live_vocab = await analysis_service.proposal_input(current, ts, canvas_id, request.proposal)
                live_sources = live_vocab.source_access_inputs
            else:
                _, _, live_sources = await analysis_service.analysis_snapshot_with_access(
                    current, ts, canvas_id, token=token, box=secret_box, clock=deps.clock
                )
        if row_slice_ev is not None and row_slice_ev.total_rows is not None:
            # 载荷携带全表总行数统计时，每次外发、重试与主备切换均同步重验 summary 档位
            analysis_service.ensure_model_target_authorized(
                model_id=model_id,
                model_name=model_name,
                provider_code=provider_code,
                is_backup=is_backup,
                tenant_id=ctx.tenant_id,
                sources=live_sources,
                purpose="summary_qa",
                requested_level=DatasetModelAccessLevel.SUMMARY,
            )
        decision = analysis_service.ensure_model_target_authorized(
            model_id=model_id,
            model_name=model_name,
            provider_code=provider_code,
            is_backup=is_backup,
            tenant_id=ctx.tenant_id,
            sources=live_sources,
            purpose=purpose,
        )
        assert decision.used_model_id is not None
        return decision.effective_level.value, decision.used_model_id

    turn = AnalysisTurn(
        intent,
        catalog,
        receipt.facts if receipt and intent == "facts" else None,
        recheck,
        retry_limit=retry_limit,
        row_slice=row_slice_ev,
        row_slice_column_labels=row_slice_labels,
        anchor=anchor,
        anchor_port=base.anchor_port if base else None,
        department_field=vocabulary.department_ref if vocabulary else None,
        target_group_ref=target_group_ref,
        target_measure_ref=target_measure_ref,
        target_operation=target_operation,  # type: ignore[arg-type]
        nl_hints=nl_hints,
        fixed_combine=fixed_combine,
        value_literals=value_literals,
        authorize_target=authorize_target,
    )
    if base is not None:
        await analysis_service.node_input(fresh, tenant, platform, base, turn, secret_box, settings)
    elif explain_kind(intent) is not None:
        await analysis_service.explain_code_node(
            fresh,
            tenant,
            platform,
            canvas_id=canvas_id,
            base=request.proposal,
            turn=turn,
            box=secret_box,
            settings=settings,
        )
    return AnalysisChat(
        turn=turn,
        base=base,
        comparison=comparison,
        aliases=receipt.aliases if receipt else (),
        groups=receipt.groups if receipt else (),
        clarification=None,
        pending_plan=None,
        confirmed_plan_id=confirmed_plan_id,
        source_access_inputs=source_access_inputs,
        purpose=purpose,
        prior_turn_count=prior_turn_count,
        inherited_context=inherited_context,
        invalidated_context_reason=invalidated_context_reason,
        prior_context=prior_context,
        lineage=receipt.lineage if receipt is not None else None,
        project_id=(
            base.project_id
            if base is not None
            else (request.proposal.project_id if request.proposal is not None else None)
        ),
    )
