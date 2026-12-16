"""分析对话的输入快照、字段绑定澄清、四档模型校验和受控回复。只供对话服务调用，不注册为 AI 工具。"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol
from uuid import UUID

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
    NlPlanHints,
    detect_injection_or_unauthorized_code,
    detect_question_clarification,
    parse_field_proposal_request,
    parse_question,
)
from app.ai.comparison import Comparison
from app.ai.protocol import AnalysisAnswer, AnalysisClarification, AnalysisFactCitation, AnalysisFieldBinding
from app.ai.tools.registry import verify_live_ai_session_state
from app.auth.authorization import has_permission_anywhere, refresh_tenant_grants
from app.auth.permissions import ANALYSIS_CANVAS_EXECUTE
from app.core.config_store import ensure_tenant_config_loaded
from app.core.errors import AppError, ErrorCode
from app.core.secret_box import SecretBox
from app.core.settings import Settings
from app.db.tenant.ai import AnalysisProposal
from app.db.tenant.analysis import DatasetModelAccessLevel
from app.engine.analytics.facts import compare_groups, format_percentage, format_value
from app.modules.ai.schemas import AnalysisChatRequest
from app.modules.analysis import service as analysis_service
from app.modules.analysis.schemas import ProposalBase
from app.tenancy import open_tenant_session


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
) -> list[AnalysisFactCitation]:
    """仅依据同次获准运行事实构造可核查数值引用，附来源、分子/分母、单位与样本局限。"""
    facts = turn.facts
    if facts is None or facts.suppressed or not facts.items:
        return []
    safe_groups = groups if groups is not None else ("",) * max((item.group for item in facts.items), default=0)
    source_desc = f"节点 {facts.node} · 本次获准运行的全部可见汇总分组"
    limitation = "仅覆盖当前运行者已授权可见分组；受小样本保护抑制或未授权范围未计入。"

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
                        source=source_desc,
                        group_label=group_label,
                        metric_label=f"{num_name}占比" if comparison.share else f"{num_name} / {den_name}",
                        operation="share" if comparison.share else "ratio",
                        value=format_percentage(val),
                        numerator=num_name,
                        denominator=den_name,
                        unit="%",
                        scope_kind="full",
                        sample_limitation=limitation,
                    )
                )
            if citations:
                return citations

    citations = []
    for item in facts.items:
        has_label = 0 < item.group <= len(safe_groups) and bool(safe_groups[item.group - 1])
        group_label = safe_groups[item.group - 1] if has_label else f"第 {item.group} 组"
        metric_label = aliases[item.metric - 1] if 0 < item.metric <= len(aliases) else f"M{item.metric}"
        citations.append(
            AnalysisFactCitation(
                node_code=facts.node,
                source=source_desc,
                group_label=group_label,
                metric_label=metric_label,
                operation=item.operation,
                value=format_value(item.value),
                numerator=None,
                denominator=None,
                unit=_unit_for_operation(item.operation),
                scope_kind="full",
                sample_limitation=limitation,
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
class AnalysisChat:
    """分析标签只供本地渲染，既不进入模型上下文，也不进入历史汇总。"""

    turn: AnalysisTurn
    base: ProposalBase | None
    comparison: Comparison | None
    aliases: tuple[str, ...]
    groups: tuple[str, ...] | None
    clarification: AnalysisClarification | None = None
    source_access_inputs: tuple[analysis_service.SourceAccessInput, ...] = ()
    purpose: analysis_service.ModelAccessPurpose = "structure_proposal"

    @property
    def question(self) -> str:
        if self.clarification is not None:
            return "请补充分析口径"
        return QUESTIONS[self.turn.intent]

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

    async def reply(self, run_id: UUID, output: object) -> tuple[AnalysisAnswer, list[ModelMessage]]:
        if self.clarification is not None:
            return self.clarification_reply(run_id)
        await self.turn.check()
        facts = self.turn.facts
        text = self.turn.answer(output, comparison=self.comparison, aliases=self.aliases, groups=self.groups)
        citations = (
            _build_fact_citations(self.turn, comparison=self.comparison, aliases=self.aliases, groups=self.groups)
            if self.turn.intent == "facts"
            else []
        )
        effective_level = (
            analysis_service.parse_model_access_level(self.turn.effective_model_access_level)
            if self.turn.effective_model_access_level
            else None
        )
        answer = AnalysisAnswer(
            run_id=run_id,
            text=text,
            node_code=facts.node if facts else None,
            suppressed=bool(facts and facts.suppressed),
            status="answered",
            clarification_questions=[],
            effective_model_access_level=effective_level,
            used_model_id=self.turn.used_model_id,
            fact_citations=citations,
        )
        # 分析历史只保存受控意图与结构答复，不留存原问题、工具载荷、模型文本或旧数值。
        safe_reply = "历史汇总不保留数值，请重新运行节点查看。" if facts else answer.text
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
        source_access_inputs=(),
        purpose="structure_proposal",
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

    # 0. 先拦截 SQL/Python 注入、越权代码执行或试图绕过签章/保护的指令（不干扰既有合法「起草 SQL/Python/公式」）
    if inject_msg := detect_injection_or_unauthorized_code(request.question):
        raise AppError(ErrorCode.VALIDATION_FAILED, inject_msg)

    # 先识别缺失业务维度、分母（如门店覆盖率缺目标门店全集分母）、时间口径或跨表匹配关系的提问，零模型调用直接澄清。
    if question_clarification := detect_question_clarification(request.question):
        available_dims: list[AnalysisFieldBinding] = []
        available_measures: list[AnalysisFieldBinding] = []
        if request.proposal is not None:
            try:
                _, _, vocab = await analysis_service.proposal_input(fresh, tenant, canvas_id, request.proposal)
            except KeyError, ValueError:
                raise AppError(ErrorCode.VALIDATION_FAILED, "请检查当前草稿") from None
            available_dims, available_measures = _candidate_bindings_from_vocabulary(vocab.bindings)
        else:
            # 确认用户至少具备访问当前分析会话的基础权限
            await analysis_service.analysis_snapshot(fresh, tenant, canvas_id)
        return _build_clarification_chat(
            question_clarification,
            available_dims=available_dims,
            available_measures=available_measures,
            retry_limit=retry_limit,
        )

    legacy_intent_error: AppError | None = None
    parsed_intent: str | None = None
    comparison: Comparison | None = None
    try:
        parsed_intent, comparison = parse_question(request.question)
    except AppError as exc:
        legacy_intent_error = exc

    nl_hints: NlPlanHints | None = None
    value_literals: dict[str, str | int | float | bool] = {}
    base = None
    anchor = None
    vocabulary = None
    receipt = None
    source_access_inputs: tuple[analysis_service.SourceAccessInput, ...] = ()
    target_group_ref: str | None = None
    target_measure_ref: str | None = None
    target_operation: str | None = None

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
                parse_field_proposal_request(request.question) if intent in {"field_summary", "field_bar"} else None
            )
    elif request.proposal is not None:
        # 协作编辑态：未命中固定句式时进入受控自然语言条件提案解析（经核准模型网关+批准代号协议，不再一刀切拒筛选）
        intent = "nl_proposal"
        field_spec = None
    else:
        assert legacy_intent_error is not None
        raise legacy_intent_error

    token = request.evidence if intent == "facts" else None

    if intent in PROPOSAL_INTENTS:
        base = request.proposal
        if not base:
            raise AppError(ErrorCode.VALIDATION_FAILED, "请先选择提案数据集或已配置的本地文件节点")
        if await tenant.scalar(
            select(AnalysisProposal.id).where(
                AnalysisProposal.conversation_id == deps.conversation_id, AnalysisProposal.turn_id == base.turn_id
            )
        ):
            raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "本轮已生成提案，请查看原提案")
        try:
            catalog, anchor, vocabulary = await analysis_service.proposal_input(fresh, tenant, canvas_id, base)
        except KeyError, ValueError:
            raise AppError(ErrorCode.VALIDATION_FAILED, "请检查当前草稿") from None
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
                raise AppError(ErrorCode.VALIDATION_FAILED, "未能解析业务字段绑定请求，请明确分组维度与统计方式")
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
                )
            target_group_ref = group_ref
            target_measure_ref = measure_ref
            target_operation = field_spec.operation
        source_access_inputs = vocabulary.source_access_inputs
        purpose: analysis_service.ModelAccessPurpose = "structure_proposal"
    else:
        catalog, receipt, source_access_inputs = await analysis_service.analysis_snapshot_with_access(
            fresh, tenant, canvas_id, token=token, box=secret_box, clock=deps.clock
        )
        if intent == "facts":
            if not has_permission_anywhere(fresh, ANALYSIS_CANVAS_EXECUTE):
                raise AppError(ErrorCode.PERMISSION_DENIED, "读取汇总需要画布执行权限")
            if receipt is None:
                raise AppError(ErrorCode.VALIDATION_FAILED, "请先运行并选中汇总节点")
        purpose = "summary_qa" if intent == "facts" else "structure_proposal"

    policy_version = fresh.grants.policy_version

    async def recheck() -> None:
        await verify_live_ai_session_state(deps)
        async with (
            deps.platform_session_factory() as ps,
            open_tenant_session(
                ctx.tenant_id, platform_session=ps, engine_pool=deps.engine_pool, now=deps.clock()
            ) as ts,
        ):
            await ensure_tenant_config_loaded(ctx.tenant_id, tenant_session=ts, platform_session=ps)
            current = await refresh_tenant_grants(ctx, ts, platform_session=ps, now=deps.clock())
            if base is not None:
                latest = await analysis_service.proposal_input(current, ts, canvas_id, base)
                changed = latest != (catalog, anchor, vocabulary) or current.grants.policy_version != policy_version
            else:
                snapshot = await analysis_service.analysis_snapshot(
                    current, ts, canvas_id, token=token, box=secret_box, clock=deps.clock
                )
                changed = snapshot != (catalog, receipt)
            if changed:
                raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "画布或权限已变更")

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
            await ensure_tenant_config_loaded(ctx.tenant_id, tenant_session=ts, platform_session=ps)
            current = await refresh_tenant_grants(ctx, ts, platform_session=ps, now=deps.clock())
            if base is not None:
                _, _, live_vocab = await analysis_service.proposal_input(current, ts, canvas_id, base)
                live_sources = live_vocab.source_access_inputs
            else:
                _, _, live_sources = await analysis_service.analysis_snapshot_with_access(
                    current, ts, canvas_id, token=token, box=secret_box, clock=deps.clock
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
        intent,  # type: ignore[arg-type]
        catalog,
        receipt.facts if receipt else None,
        recheck,
        retry_limit=retry_limit,
        anchor=anchor,
        anchor_port=base.anchor_port if base else None,
        department_field=vocabulary.department_ref if vocabulary else None,
        target_group_ref=target_group_ref,
        target_measure_ref=target_measure_ref,
        target_operation=target_operation,  # type: ignore[arg-type]
        nl_hints=nl_hints,
        value_literals=value_literals,
        authorize_target=authorize_target,
    )
    if base is not None:
        await analysis_service.node_input(fresh, tenant, base, turn, secret_box, settings)
    return AnalysisChat(
        turn=turn,
        base=base,
        comparison=comparison,
        aliases=receipt.aliases if receipt else (),
        groups=receipt.groups if receipt else (),
        clarification=None,
        source_access_inputs=source_access_inputs,
        purpose=purpose,
    )
