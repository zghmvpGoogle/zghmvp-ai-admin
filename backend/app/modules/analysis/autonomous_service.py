"""第三阶段有界预算 AI 自主探索、可关闭主动洞察与预算看板服务层（Q19 / Q25 / Q44 / Q54）。

不注册为 AI 工具：本模块管控 AI 自主探索状态机、预算硬拦截、独立工作副本隔离、个人草稿写入与主动洞察租户开关，
属于服务端编排与安全门禁，不得开放给 AI 智能体自行调用或绕过。

核心安全与工程不变量：
1. 独立工作副本隔离：任务启动时深拷贝正式画布定义至 working_plan_json，每步仅修改工作副本并保存前后快照，
   绝不直接覆写正式画布 AnalysisCanvas.definition；
2. 确定性单步撤销与草稿落点：undo_last_step 将工作副本确定性恢复至最近已完成步骤的 plan_before_json
   （且绝不退还已消耗步数/令牌），apply_task_to_draft 仅写入调用者个人草稿 AnalysisDraft；
3. 有界步数与令牌硬拦截：每步执行前强校验租户生效上限与任务预算，任一不足立即置为 budget_exhausted 并拒绝执行；
4. 四档模型访问交集与认识论标注：遵循 model_access.py 计算上限，涉人未保护来源绝不升档至 sample/detail；
   每条发现强制归类为 fact / statistical_finding / hypothesis / recommendation / limitation，假设与建议绝不冒充事实；
5. 可关闭主动洞察：analysis.proactive_insights_disabled=True 时写触发 Fail-Fast 返回 403 且不建任务，
   只读查询返回 disabled=True；
6. 全链路白名单审计：每次任务生命周期变更均写入 TenantAuditAction.ANALYSIS_AUTONOMOUS_TASK，不含任何业务明细行。
"""

from __future__ import annotations

import copy
import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from typing import Any, Final, cast
from uuid import UUID, uuid4

import sqlalchemy as sa
from pydantic import JsonValue
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.analysis import NodeKind, detect_question_clarification
from app.ai.autonomous import (
    AutonomousAggOp,
    AutonomousColumnRole,
    AutonomousDecisionResult,
    AutonomousDecisionTurn,
    AutonomousEncodedContext,
    AutonomousEncodedEdge,
    AutonomousEncodedFilterHint,
    AutonomousEncodedNode,
    AutonomousEncodedSource,
    AutonomousEncodedStep,
    AutonomousFilterOp,
    AutonomousGoalIntentCode,
    AutonomousModelAction,
    AutonomousPortName,
    AutonomousStepDecision,
    run_autonomous_decision,
    validate_autonomous_prompt_version,
)
from app.ai.gateway import GatewayModel, InnerModelBuilder, ResolvedSceneRoute, resolve_scene_route
from app.auth import TenantAuditAction, TenantContext, write_tenant_audit
from app.auth.analysis_access import evaluate_dataset_access, evaluate_project_access
from app.auth.authorization import align_read_grants_to_snapshot, refresh_tenant_grants
from app.auth.guard import UtcClock, enter_tenant_write_guard, read_clock, utc_now
from app.auth.permissions import AI_ASSISTANT_USE, ANALYSIS_CANVAS_MANAGE, ANALYSIS_CANVAS_READ
from app.auth.tenant_audit import TenantAuditActorType, TenantAuditOutcome
from app.core.config_registry import (
    ANALYSIS_AUTONOMOUS_MAX_STEPS_KEY,
    ANALYSIS_AUTONOMOUS_TOKEN_BUDGET_KEY,
    ANALYSIS_PROACTIVE_INSIGHTS_DISABLED_KEY,
)
from app.core.config_store import ConfigStoreNotReady, ensure_tenant_config_loaded, get_tenant_config_value
from app.core.errors import AppError, ErrorCode
from app.core.secret_box import SecretBox
from app.core.settings import Settings
from app.db.ai_enums import AiScene
from app.db.platform.ai import AiModel, AiPlatformSceneRoute
from app.db.tenant.ai import AiTenantSceneRoute
from app.db.tenant.analysis import (
    AnalysisAutonomousMode,
    AnalysisAutonomousStatus,
    AnalysisAutonomousStep,
    AnalysisAutonomousStepStatus,
    AnalysisAutonomousTask,
    AnalysisCanvas,
    AnalysisDataset,
    AnalysisDraft,
    DatasetModelAccessLevel,
)
from app.engine.analytics.ml_ops import TsForecastNode
from app.engine.analytics.nodes import DatasetNode, ExcelNode, FilterNode
from app.engine.analytics.plan import Parameter, Plan
from app.engine.analytics.processing import DeduplicateNode
from app.modules.analysis import phase3_autonomous_schemas as p3
from app.modules.analysis import schemas as dto
from app.modules.analysis.model_access import (
    ModelAccessCandidate,
    SourceAccessInput,
    build_model_candidate_from_route_target,
    ensure_model_target_authorized,
    min_model_access_level,
    model_access_label_zh,
    parse_model_access_level,
    read_tenant_allowed_model_access_levels,
    select_qualified_model_candidate,
)
from app.modules.analysis.validation import (
    all_columns_for_definition,
    authorized_dependencies,
    canvas_access,
    dataset_versions,
    draft_owner,
    require_permission,
    stored_plan,
    visible_fields_for_definition,
)
from app.tenancy import TenantEnginePool, open_tenant_session

# 执行前最小必要预检令牌阈值（避免已耗尽或明显不足的预算发出无效外发；执行后按网关实测 Token 严格累计结算）
_MIN_STEP_PREFLIGHT_TOKENS: Final[int] = 250
_COST_CNY_QUANT: Final[Decimal] = Decimal("0.000001")

_CANVAS_UNAVAILABLE_MESSAGE: Final[str] = "画布不可用"
_TASK_NOT_FOUND_MESSAGE: Final[str] = "自主探索任务不存在"
_OWNER_ONLY_MESSAGE: Final[str] = "仅任务发起人可操作该自主探索任务"
_PROACTIVE_DISABLED_MESSAGE: Final[str] = "当前租户已关闭主动分析洞察功能"


@dataclass(frozen=True, slots=True)
class _AutonomousLimits:
    max_steps_limit: int
    token_budget_limit: int
    proactive_insights_disabled: bool


@dataclass(frozen=True, slots=True)
class _AutonomousSourceSpec:
    """单个受权数据来源节点的结构与权限摘要，供显式字段与多来源消歧绑定使用。"""

    node_id: str
    source_name: str
    port: str
    dimensions: tuple[str, ...]
    measures: tuple[str, ...]
    person_related: bool


@dataclass(frozen=True, slots=True)
class _AutonomousCanvasContext:
    canvas: AnalysisCanvas
    plan: Plan
    can_edit_canvas: bool
    project_archived: bool
    source_node_id: str | None
    source_nodes: tuple[_AutonomousSourceSpec, ...]
    dimensions: tuple[str, ...]
    measures: tuple[str, ...]
    person_related: bool
    source_count: int
    model_access_level_ceiling: DatasetModelAccessLevel
    source_access_inputs: tuple[SourceAccessInput, ...] = ()
    used_model_id: UUID | None = None
    used_model_name: str | None = None
    model_denied_reason: str | None = None
    model_denied_message: str | None = None


def _require_autonomous_employee(ctx: TenantContext) -> tuple[UUID, UUID]:
    """确保自主探索与主动洞察仅由本租户员工人类账号执行，阻断服务账号与排障会话。"""
    account_id = ctx.require_human_account_id("AI 自主探索仅供本租户员工使用")
    if ctx.is_support_session or ctx.is_service_account or ctx.employee_id is None:
        raise AppError(ErrorCode.PERMISSION_DENIED, "AI 自主探索仅供本租户员工使用")
    return account_id, ctx.employee_id


def _read_autonomous_limits(tenant_id: UUID) -> _AutonomousLimits:
    """从配置仓库读取当前租户生效的自主探索上限与主动洞察开关（配置未就绪严格 Fail-Closed）。"""
    try:
        raw_steps = get_tenant_config_value(ANALYSIS_AUTONOMOUS_MAX_STEPS_KEY, tenant_id)
        raw_tokens = get_tenant_config_value(ANALYSIS_AUTONOMOUS_TOKEN_BUDGET_KEY, tenant_id)
        raw_disabled = get_tenant_config_value(ANALYSIS_PROACTIVE_INSIGHTS_DISABLED_KEY, tenant_id)
    except ConfigStoreNotReady as exc:
        raise AppError(ErrorCode.AI_UNAVAILABLE, "租户自主探索预算配置未就绪，已停止执行") from exc

    if type(raw_steps) is not int or not (1 <= raw_steps <= 20):
        raise AppError(ErrorCode.AI_UNAVAILABLE, "租户自主探索最大步数配置无效，已停止执行")
    if type(raw_tokens) is not int or not (1000 <= raw_tokens <= 500_000):
        raise AppError(ErrorCode.AI_UNAVAILABLE, "租户自主探索令牌预算配置无效，已停止执行")
    if not isinstance(raw_disabled, bool):
        raise AppError(ErrorCode.AI_UNAVAILABLE, "租户主动分析洞察开关配置无效，已停止执行")

    return _AutonomousLimits(
        max_steps_limit=raw_steps,
        token_budget_limit=raw_tokens,
        proactive_insights_disabled=raw_disabled,
    )


async def _load_model_candidate(
    platform: AsyncSession,
    *,
    model_id: UUID,
    tenant_id: UUID,
    is_backup: bool,
) -> ModelAccessCandidate | None:
    model_obj = await platform.get(AiModel, model_id)
    if model_obj is None or not model_obj.enabled:
        return None
    return build_model_candidate_from_route_target(
        model_id=model_obj.id,
        model_name=model_obj.model_name,
        provider_code=model_obj.provider_code.value,
        is_backup=is_backup,
        tenant_id=tenant_id,
    )


async def _resolve_sources_model_access(
    db: AsyncSession,
    platform: AsyncSession,
    *,
    tenant_id: UUID,
    sources: Sequence[SourceAccessInput],
) -> tuple[DatasetModelAccessLevel, UUID | None, str | None, str | None, str | None]:
    """严格遵循 model_access.py 逐实际主/备模型交集规则计算四档模型访问上限（空授权一律 Fail-Closed 为 NONE）。"""
    tenant_allowed = read_tenant_allowed_model_access_levels(tenant_id)
    if not sources:
        return DatasetModelAccessLevel.NONE, None, None, "no_sources", "当前画布缺少可用数据来源"

    # 1. 优先读取分析对话场景（analysis_chat）的租户/平台真实主备模型路由，按实际主备模型逐个核验四档交集
    tenant_route = await db.scalar(
        sa.select(AiTenantSceneRoute).where(AiTenantSceneRoute.scene == AiScene.ANALYSIS_CHAT).limit(1)
    )
    primary_model_id: UUID | None = tenant_route.primary_model_id if tenant_route is not None else None
    backup_model_id: UUID | None = tenant_route.backup_model_id if tenant_route is not None else None
    if primary_model_id is None:
        platform_route = await platform.scalar(
            sa.select(AiPlatformSceneRoute).where(AiPlatformSceneRoute.scene == AiScene.ANALYSIS_CHAT).limit(1)
        )
        if platform_route is not None:
            primary_model_id = platform_route.primary_model_id
            backup_model_id = platform_route.backup_model_id

    if primary_model_id is None:
        # 严格与 app/ai/gateway.py 对齐：未配置 analysis_chat 主备路由时直接 Fail-Closed，
        # 绝不回退读取无关或不存在的模型 UUID 授权放行。
        return (
            DatasetModelAccessLevel.NONE,
            None,
            None,
            "route_not_configured",
            "当前分析对话场景（analysis_chat）尚未配置主备模型路由，已按 Fail-Closed 停止执行",
        )

    primary_cand = await _load_model_candidate(
        platform, model_id=primary_model_id, tenant_id=tenant_id, is_backup=False
    )
    backup_cand: ModelAccessCandidate | None = None
    if backup_model_id is not None:
        backup_cand = await _load_model_candidate(
            platform, model_id=backup_model_id, tenant_id=tenant_id, is_backup=True
        )
    candidates: list[ModelAccessCandidate] = [c for c in (primary_cand, backup_cand) if c is not None]
    if not candidates:
        return (
            DatasetModelAccessLevel.NONE,
            None,
            None,
            "primary_model_unavailable",
            "当前分析场景主备模型均不可用，已按 Fail-Closed 停止执行",
        )
    selected_cand, decision = select_qualified_model_candidate(
        candidates,
        sources=sources,
        purpose="detail_analysis",
        requested_level=DatasetModelAccessLevel.SCHEMA,
        tenant_allowed_levels=tenant_allowed,
    )
    if not decision.allowed or selected_cand is None:
        return (
            DatasetModelAccessLevel.NONE,
            None,
            None,
            decision.denied_reason or "model_access_denied",
            decision.denied_message or "主备模型均未获得当前画布所需数据访问档位，已停止执行",
        )
    return (
        decision.ceiling_level,
        selected_cand.model_id,
        selected_cand.model_name,
        None,
        None,
    )


async def _load_autonomous_canvas_context(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    canvas_id: UUID,
) -> _AutonomousCanvasContext:
    """实时核对画布读权、项目成员角色、依赖数据集授权与四档模型访问交集上限；越权或非成员返回 404。"""
    require_permission(ctx, ANALYSIS_CANVAS_READ)
    row = await db.get(AnalysisCanvas, canvas_id)
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, _CANVAS_UNAVAILABLE_MESSAGE)

    access = await canvas_access(ctx, db, row)
    if (
        not access.can_read
        or await authorized_dependencies(ctx, db, row.dataset_ids, project_id=row.project_id) is None
    ):
        raise AppError(ErrorCode.NOT_FOUND, _CANVAS_UNAVAILABLE_MESSAGE)

    project_archived = False
    if row.project_id is not None:
        proj = await evaluate_project_access(db, ctx=ctx, project_id=row.project_id)
        if not proj.can_read:
            raise AppError(ErrorCode.NOT_FOUND, _CANVAS_UNAVAILABLE_MESSAGE)
        project_archived = proj.archived

    plan = stored_plan(row)

    source_access_inputs: list[SourceAccessInput] = []
    source_nodes: list[_AutonomousSourceSpec] = []
    dimensions: list[str] = []
    measures: list[str] = []
    seen_dims: set[str] = set()
    seen_measures: set[str] = set()
    any_person_related = False
    primary_source_node_id: str | None = None

    for node in plan.nodes:
        if isinstance(node, DatasetNode):
            if primary_source_node_id is None:
                primary_source_node_id = node.id
            ds_row = await db.get(AnalysisDataset, node.config.dataset_id)
            if ds_row is None:
                raise AppError(ErrorCode.NOT_FOUND, _CANVAS_UNAVAILABLE_MESSAGE)
            definition = dto.DatasetDefinition.model_validate(ds_row.definition)
            all_cols = all_columns_for_definition(definition)
            policy_access = await evaluate_dataset_access(
                db,
                ctx=ctx,
                dataset=ds_row,
                target_project_id=row.project_id,
                required_operation="read",
                all_columns=all_cols,
            )
            if not policy_access.allowed:
                raise AppError(ErrorCode.NOT_FOUND, _CANVAS_UNAVAILABLE_MESSAGE)
            visible_fields = visible_fields_for_definition(definition, policy_access=policy_access)
            if not visible_fields:
                raise AppError(ErrorCode.NOT_FOUND, _CANVAS_UNAVAILABLE_MESSAGE)
            node_dims: list[str] = []
            node_measures: list[str] = []
            for col_name, role in visible_fields.items():
                if role == "dimension":
                    node_dims.append(col_name)
                    if col_name not in seen_dims:
                        seen_dims.add(col_name)
                        dimensions.append(col_name)
                elif role == "measure":
                    node_measures.append(col_name)
                    if col_name not in seen_measures:
                        seen_measures.add(col_name)
                        measures.append(col_name)
            is_person = (
                bool(definition.external.person_related) if definition.external else definition.kind == "employees"
            )
            if is_person:
                any_person_related = True
            source_nodes.append(
                _AutonomousSourceSpec(
                    node_id=node.id,
                    source_name=ds_row.name,
                    port="output",
                    dimensions=tuple(node_dims),
                    measures=tuple(node_measures),
                    person_related=is_person,
                )
            )
            source_access_inputs.append(
                SourceAccessInput(
                    source_id=f"dataset:{ds_row.id}",
                    source_kind=definition.kind,
                    policy_model_access_level=policy_access.model_access_level,
                    has_explicit_policy=not policy_access.uses_legacy_object_grants,
                    uses_legacy_object_grants=policy_access.uses_legacy_object_grants,
                    person_related=is_person,
                    protected_summary_available=False,
                    has_masked_or_hidden_columns=bool(
                        policy_access.masked_columns
                        or policy_access.hidden_columns
                        or policy_access.partially_hidden_columns
                    ),
                )
            )
        elif isinstance(node, ExcelNode):
            if primary_source_node_id is None:
                primary_source_node_id = node.id
            node_dims = []
            node_measures = []
            for col_name, role in node.config.columns.items():
                if role == "dimension":
                    node_dims.append(col_name)
                    if col_name not in seen_dims:
                        seen_dims.add(col_name)
                        dimensions.append(col_name)
                elif role == "measure":
                    node_measures.append(col_name)
                    if col_name not in seen_measures:
                        seen_measures.add(col_name)
                        measures.append(col_name)
            source_nodes.append(
                _AutonomousSourceSpec(
                    node_id=node.id,
                    source_name=node.label or node.id,
                    port="output",
                    dimensions=tuple(node_dims),
                    measures=tuple(node_measures),
                    person_related=False,
                )
            )
            source_access_inputs.append(
                SourceAccessInput(
                    source_id=f"excel:{node.id}",
                    source_kind="excel",
                    policy_model_access_level=DatasetModelAccessLevel.SCHEMA,
                    has_explicit_policy=True,
                    uses_legacy_object_grants=False,
                    person_related=False,
                    protected_summary_available=False,
                )
            )

    ceiling, used_model_id, used_model_name, denied_reason, denied_msg = await _resolve_sources_model_access(
        db,
        platform,
        tenant_id=ctx.tenant_id,
        sources=source_access_inputs,
    )
    return _AutonomousCanvasContext(
        canvas=row,
        plan=plan,
        can_edit_canvas=access.can_edit and not project_archived,
        project_archived=project_archived,
        source_node_id=primary_source_node_id,
        source_nodes=tuple(source_nodes),
        dimensions=tuple(dimensions),
        measures=tuple(measures),
        person_related=any_person_related,
        source_count=len(source_access_inputs),
        model_access_level_ceiling=ceiling,
        source_access_inputs=tuple(source_access_inputs),
        used_model_id=used_model_id,
        used_model_name=used_model_name,
        model_denied_reason=denied_reason,
        model_denied_message=denied_msg,
    )


def _assert_model_ceiling_allows_exploration(
    ceiling: DatasetModelAccessLevel,
    *,
    denied_reason: str | None = None,
    denied_message: str | None = None,
) -> None:
    if ceiling is DatasetModelAccessLevel.NONE:
        if denied_reason in ("route_not_configured", "primary_model_unavailable"):
            raise AppError(
                ErrorCode.AI_UNAVAILABLE,
                denied_message or "当前分析对话场景尚未配置可用主备模型路由，已停止执行",
                detail={
                    "reason": denied_reason,
                    "ceiling_level": DatasetModelAccessLevel.NONE.value,
                },
            )
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            denied_message or "当前画布来源或租户策略未开放任何模型数据访问档位（禁止外发），无法执行自主探索",
            detail={
                "reason": denied_reason or "model_access_denied",
                "ceiling_level": DatasetModelAccessLevel.NONE.value,
            },
        )


def _parse_optional_uuid(raw: object) -> UUID | None:
    if isinstance(raw, UUID):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            return UUID(raw.strip())
        except ValueError:
            return None
    return None


def _parse_nonneg_int(raw: object) -> int:
    if isinstance(raw, bool):
        return 0
    if isinstance(raw, int):
        return max(0, raw)
    if isinstance(raw, str) and raw.strip().isdigit():
        return int(raw.strip())
    return 0


def _parse_cost_cny(raw: object) -> Decimal | None:
    if isinstance(raw, Decimal):
        return max(Decimal("0"), raw)
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return max(Decimal("0"), Decimal(str(raw)))
    if isinstance(raw, str) and raw.strip():
        try:
            return max(Decimal("0"), Decimal(raw.strip()))
        except InvalidOperation:
            return None
    return None


def _format_cost_cny(amount: Decimal) -> str:
    return f"{max(Decimal('0'), amount).quantize(_COST_CNY_QUANT):.6f}"


def _serialize_step(row: AnalysisAutonomousStep) -> p3.AutonomousStepItem:
    evidence = row.evidence_json if isinstance(row.evidence_json, dict) else {}
    nodes_executed = bool(evidence.get("nodes_executed", False))
    is_actual = evidence.get("tokens_accounting_mode") == "actual"
    tokens_is_estimated = not is_actual
    input_tokens = _parse_nonneg_int(evidence.get("gateway_input_tokens")) if is_actual else 0
    output_tokens = _parse_nonneg_int(evidence.get("gateway_output_tokens")) if is_actual else 0
    actual_cost_cny = (
        _format_cost_cny(_parse_cost_cny(evidence.get("gateway_cost_cny")) or Decimal("0")) if is_actual else None
    )
    raw_source = evidence.get("decision_source")
    if raw_source is None:
        decision_source: p3.AutonomousDecisionSource | None = None
    elif raw_source == "model":
        decision_source = "model"
    else:
        raise AppError(
            ErrorCode.INTERNAL_ERROR,
            "自主探索步骤决策来源字段非法",
            detail={"step_id": str(row.id), "decision_source": str(raw_source)},
        )
    model_id = _parse_optional_uuid(evidence.get("model_id"))
    raw_model_name = evidence.get("model_name")
    model_name = str(raw_model_name).strip() if isinstance(raw_model_name, str) and raw_model_name.strip() else None
    raw_rationale = evidence.get("decision_rationale")
    decision_rationale = (
        str(raw_rationale).strip() if isinstance(raw_rationale, str) and raw_rationale.strip() else None
    )
    ai_run_id = _parse_optional_uuid(evidence.get("ai_run_id"))
    return p3.AutonomousStepItem(
        id=row.id,
        task_id=row.task_id,
        step_no=int(row.step_no),
        action_kind=row.action_kind,
        status=cast(p3.AutonomousStepStatus, row.status),
        summary=row.summary,
        plan_before_json=copy.deepcopy(row.plan_before_json),
        plan_after_json=copy.deepcopy(row.plan_after_json),
        evidence_json=copy.deepcopy(row.evidence_json),
        tokens_used=int(row.tokens_used),
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        actual_cost_cny=actual_cost_cny,
        tokens_is_estimated=tokens_is_estimated,
        nodes_executed=nodes_executed,
        decision_source=decision_source,
        model_id=model_id,
        model_name=model_name,
        decision_rationale=decision_rationale,
        ai_run_id=ai_run_id,
        created_at=row.created_at,
    )


def _parse_findings(raw_items: Sequence[dict[str, Any]]) -> list[p3.AutonomousFindingItem]:
    return [p3.AutonomousFindingItem.model_validate(item) for item in raw_items]


def _serialize_task(
    row: AnalysisAutonomousTask,
    *,
    steps: Sequence[AnalysisAutonomousStep] = (),
) -> p3.AutonomousTaskItem:
    remaining_steps = max(0, int(row.max_steps) - int(row.used_steps))
    remaining_tokens = max(0, int(row.token_budget) - int(row.used_tokens))
    serialized_steps = [_serialize_step(s) for s in steps]
    nodes_executed = any(s.nodes_executed for s in serialized_steps)
    if serialized_steps:
        has_actual = any(not s.tokens_is_estimated for s in serialized_steps)
        has_estimated = any(s.tokens_is_estimated for s in serialized_steps)
        tokens_is_estimated = has_estimated and not has_actual
        if has_actual:
            # 累加全部真实计量步骤（含已撤销步骤），确保撤销不退还已产生的真实费用
            total_cny = sum(
                (
                    _parse_cost_cny(s.actual_cost_cny) or Decimal("0")
                    for s in serialized_steps
                    if not s.tokens_is_estimated
                ),
                Decimal("0"),
            )
            actual_cost_cny: str | None = _format_cost_cny(total_cny)
        else:
            actual_cost_cny = None
    else:
        tokens_is_estimated = int(row.estimated_cost_micro_usd) > 0
        actual_cost_cny = None if tokens_is_estimated else _format_cost_cny(Decimal("0"))
    return p3.AutonomousTaskItem(
        id=row.id,
        canvas_id=row.canvas_id,
        project_id=row.project_id,
        goal=row.goal,
        mode=cast(p3.AutonomousTaskMode, row.mode),
        status=cast(p3.AutonomousTaskStatus, row.status),
        max_steps=int(row.max_steps),
        used_steps=int(row.used_steps),
        remaining_steps=remaining_steps,
        token_budget=int(row.token_budget),
        used_tokens=int(row.used_tokens),
        remaining_tokens=remaining_tokens,
        actual_cost_cny=actual_cost_cny,
        estimated_cost_micro_usd=int(row.estimated_cost_micro_usd),
        tokens_is_estimated=tokens_is_estimated,
        nodes_executed=nodes_executed,
        model_access_level_ceiling=parse_model_access_level(row.model_access_level_ceiling),
        working_plan_json=copy.deepcopy(row.working_plan_json),
        base_canvas_version=int(row.base_canvas_version),
        findings=_parse_findings(row.findings_json or ()),
        applied_to_draft=bool(row.applied_to_draft),
        owner_employee_id=row.owner_employee_id,
        version=int(row.version),
        steps=serialized_steps,
        created_at=row.created_at,
        updated_at=row.updated_at,
        finished_at=row.finished_at,
    )


async def _load_task_steps(db: AsyncSession, task_id: UUID) -> list[AnalysisAutonomousStep]:
    rows = (
        await db.scalars(
            sa.select(AnalysisAutonomousStep)
            .where(AnalysisAutonomousStep.task_id == task_id)
            .order_by(AnalysisAutonomousStep.step_no.asc(), AnalysisAutonomousStep.id.asc())
        )
    ).all()
    return list(rows)


async def _load_owned_task_for_update(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    task_id: UUID,
    account_id: UUID,
    employee_id: UUID,
) -> tuple[AnalysisAutonomousTask, _AutonomousCanvasContext]:
    """锁定读取自主探索任务，强制校验项目/画布访问权（非成员 404）与任务所有者身份（非所有者 403）。"""
    task = await db.scalar(
        sa.select(AnalysisAutonomousTask).where(AnalysisAutonomousTask.id == task_id).with_for_update()
    )
    if task is None:
        raise AppError(ErrorCode.NOT_FOUND, _TASK_NOT_FOUND_MESSAGE)

    # 先验证画布及所属项目可读性：非项目成员或撤权用户一律返回 404，避免暴露任务存在性。
    canvas_ctx = await _load_autonomous_canvas_context(ctx, db, platform, task.canvas_id)

    if task.owner_employee_id != employee_id or task.owner_account_id != account_id:
        raise AppError(ErrorCode.PERMISSION_DENIED, _OWNER_ONLY_MESSAGE)

    return task, canvas_ctx


async def _audit_autonomous_task(
    db: AsyncSession,
    *,
    account_id: UUID,
    employee_id: UUID,
    task: AnalysisAutonomousTask,
    operation: str,
    outcome: TenantAuditOutcome = TenantAuditOutcome.ALLOWED,
    denied_reason: str | None = None,
) -> None:
    """按白名单字段写入 ANALYSIS_AUTONOMOUS_TASK 审计事件（严禁记录任何业务行数据）。"""
    effective_denied_reason = (
        denied_reason if denied_reason is not None else (operation if outcome is TenantAuditOutcome.DENIED else None)
    )
    await write_tenant_audit(
        db,
        action=TenantAuditAction.ANALYSIS_AUTONOMOUS_TASK,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=account_id,
        actor_employee_id=employee_id,
        outcome=outcome,
        denied_reason=effective_denied_reason,
        target_type="analysis_autonomous_task",
        target_id=task.id,
        detail={
            "task_id": str(task.id),
            "canvas_id": str(task.canvas_id),
            "operation": operation,
            "mode": str(task.mode),
            "status": str(task.status),
            "used_steps": int(task.used_steps),
            "used_tokens": int(task.used_tokens),
        },
    )


def _min_step_preflight_tokens() -> int:
    """调用核准模型前的最小必要预算准入门槛（避免剩余预算已耗尽或明显不足时发出无效外发）。"""
    return _MIN_STEP_PREFLIGHT_TOKENS


def _next_unique_key(existing: set[str], prefix: str, step_no: int) -> str:
    candidate = f"{prefix}_s{step_no}"
    suffix = 1
    while candidate in existing:
        candidate = f"{prefix}_s{step_no}_{suffix}"
        suffix += 1
    return candidate


def _find_latest_node_of_types(nodes: list[dict[str, Any]], types: set[str]) -> dict[str, Any] | None:
    for node in reversed(nodes):
        if isinstance(node, dict) and node.get("type") in types:
            return node
    return None


def _ensure_positions(plan_dict: dict[str, Any]) -> dict[str, dict[str, int]]:
    raw_positions = plan_dict.get("positions")
    positions: dict[str, dict[str, int]] = dict(raw_positions) if isinstance(raw_positions, dict) else {}
    nodes = plan_dict.get("nodes")
    if isinstance(nodes, list):
        for idx, node in enumerate(nodes):
            if isinstance(node, dict) and isinstance(node.get("id"), str):
                nid = node["id"]
                if nid not in positions:
                    positions[nid] = {"x": 80 + idx * 240, "y": 120}
    plan_dict["positions"] = positions
    return positions


def _measures_from_aggregate_node(agg_node: dict[str, Any] | None) -> tuple[str, ...]:
    if agg_node is None:
        return ()
    cfg = agg_node.get("config")
    if not isinstance(cfg, dict):
        return ()
    measures = cfg.get("measures")
    if not isinstance(measures, list):
        return ()
    return tuple(str(m["alias"]) for m in measures if isinstance(m, dict) and isinstance(m.get("alias"), str))


_NON_FIELD_ASCII_TOKENS: Final[frozenset[str]] = frozenset(
    {
        "profile_schema",
        "add_summary",
        "add_anomaly_check",
        "add_forecast",
        "synthesize_findings",
        "output",
        "matched",
        "unmatched",
        "main",
        "sum",
        "avg",
        "mean",
        "min",
        "max",
        "count",
        "distinct_person",
        "row_count",
        "person_count",
        "top",
        "topk",
        "pct",
        "rank",
        "percent_rank",
        "moving_avg",
        "holt",
        "holt_linear",
        "ts_forecast",
        "horizon",
        "periods",
        "steps",
        "next",
        "future",
        "ma",
        "ma3",
        "p95",
        "p99",
        "zscore",
        "iqr",
        "by",
        "group",
        "order",
        "sort",
        "on",
        "of",
        "for",
        "in",
        "to",
        "from",
        "with",
        "and",
        "or",
        "as",
        "vs",
        "the",
        "a",
        "an",
        "ai",
        "kpi",
        "roi",
        "yoy",
        "mom",
        "q1",
        "q2",
        "q3",
        "q4",
        "v1",
        "v2",
        "v3",
        "table",
        "bar",
        "line",
        "chart",
        "summary",
        "anomaly",
        "forecast",
        "trend",
        "split",
        "filter",
        "csv",
        "json",
        "excel",
        "xlsx",
        "sql",
        "http",
        "https",
    }
)
_ASCII_TOKEN_RE: Final[re.Pattern[str]] = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z_][A-Za-z0-9_]*(?![A-Za-z0-9_])")
_FIELD_CUE_ASCII_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:(?:按|以|对|求|计算|统计|汇总|分组|预测|监测|检测|分析|查看|筛选|排序|字段|列|维度|度量|指标)\s*"
    r"|\b(?:group\s+by|by|sum|avg|mean|min|max|on|of)\s+)"
    r"[「『\"'`]?([A-Za-z_][A-Za-z0-9_]*)[」』\"'`]?",
    re.IGNORECASE,
)
_CN_EXPLICIT_FIELD_CUE_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:字段|列|维度|度量|指标)\s*[「『\"'`]+([^\s「」『』\"'`,，。；;、：:]+)[」』\"'`]+"
)
# 通用白名单放行词表：仅剥离纯语法虚词、纯分析动作词、聚合/窗口数学词与显式上游/分流引用；
# 严禁收录任何可能指代业务列名的名词（如“分类/来源/数量/次数/结构/表现/波动/情况/变化/高位/低位/数据/明细/结果”等）。
_ALLOWED_CN_COMMON_TERMS: Final[frozenset[str]] = frozenset(
    {
        # 复合动作、问句与统计操作词
        "是否有异常",
        "有没有异常",
        "异常检测",
        "异常监测",
        "异常分位",
        "异常排查",
        "异常核查",
        "异常筛查",
        "异常值",
        "异常点",
        "趋势预测",
        "走势预测",
        "移动平均",
        "分组汇总",
        "保护汇总",
        "前置汇总",
        "上游汇总",
        "当前汇总",
        "汇总结果",
        "上游结果",
        "当前结果",
        "输出结果",
        "输出端口",
        "维度下",
        "离群点",
        "离群值",
        "百分位",
        "平均值",
        "最大值",
        "最小值",
        "接下来",
        "是否有",
        "有没有",
        "能不能",
        "帮我",
        "帮忙",
        "请帮",
        "看下",
        "看一下",
        "查一下",
        "做一下",
        "一下",
        "一个",
        "进行",
        "执行",
        "运行",
        "开始",
        "继续",
        "后续",
        "追加",
        "新增",
        "创建",
        "生成",
        "构建",
        "构造",
        "建立",
        "配置",
        "设置",
        "查看",
        "检查",
        "核查",
        "排查",
        "筛查",
        "检验",
        "验证",
        "分析",
        "探索",
        "巡检",
        "聚焦",
        "对比",
        "比较",
        "展示",
        "输出",
        "计算",
        "统计",
        "汇总",
        "聚合",
        "分组",
        "分别",
        "求和",
        "加总",
        "总和",
        "合计",
        "总额",
        "总计",
        "平均",
        "均值",
        "最大",
        "最高",
        "峰值",
        "最小",
        "最低",
        "异常",
        "离群",
        "检测",
        "监测",
        "趋势",
        "走势",
        "预测",
        "基线",
        "平滑",
        "分位",
        "排名",
        "排序",
        "升序",
        "降序",
        "分布",
        "未命中",
        "不命中",
        "命中",
        "未匹配",
        "不匹配",
        "匹配",
        "分流",
        "分支",
        "端口",
        "上游",
        "前置",
        "当前",
        "全局",
        "全表",
        "全量",
        "全部",
        "所有",
        "维度",
        "度量",
        "指标",
        "字段",
        "按照",
        "依据",
        "根据",
        "针对",
        "基于",
        "围绕",
        "通过",
        "使用",
        "采用",
        "关于",
        "以及",
        "并且",
        "或者",
        "还有",
        "同时",
        "另外",
        "是否",
        "如何",
        "怎么",
        "怎样",
        # 单字纯介词、动词与语气助词
        "按",
        "以",
        "各",
        "对",
        "求",
        "做",
        "看",
        "在",
        "从",
        "到",
        "为",
        "与",
        "和",
        "及",
        "并",
        "或",
        "的",
        "了",
        "呢",
        "吗",
        "吧",
        "列",
        "请",
        "把",
        "将",
        "给",
        "只",
        "仅",
        "再",
        "先",
        "后",
        "有",
        "无",
    }
)
# 仅在 add_summary 推导 count / distinct_person 时放行的计数/去重口径词（绝不在异常检测/趋势预测中放行）。
_ALLOWED_CN_SUMMARY_COUNT_TERMS: Final[frozenset[str]] = frozenset(
    {
        "去重人数",
        "总人数",
        "人数",
        "总行数",
        "行数",
        "条数",
        "笔数",
        "计数",
        "记录数",
    }
)
# 仅在 add_forecast 推导时间序列预测参数时放行的预测语法词（严禁收录“月份/日期/时间”等可能指代业务列名的词）。
_ALLOWED_CN_FORECAST_TERMS: Final[frozenset[str]] = frozenset(
    {
        "时间序列预测",
        "时序预测",
        "线性平滑",
        "时间周期列",
        "时间列",
        "周期列",
        "预测步长",
        "预测期数",
        "预测周期",
        "步长",
        "外推",
        "未来",
        "作为",
    }
)
_ALLOWED_CN_COMMON_RE: Final[re.Pattern[str]] = re.compile(
    "|".join(re.escape(term) for term in sorted(_ALLOWED_CN_COMMON_TERMS, key=len, reverse=True))
)
_ALLOWED_CN_SUMMARY_RE: Final[re.Pattern[str]] = re.compile(
    "|".join(
        re.escape(term)
        for term in sorted(_ALLOWED_CN_COMMON_TERMS | _ALLOWED_CN_SUMMARY_COUNT_TERMS, key=len, reverse=True)
    )
)
_ALLOWED_CN_FORECAST_RE: Final[re.Pattern[str]] = re.compile(
    "|".join(
        re.escape(term) for term in sorted(_ALLOWED_CN_COMMON_TERMS | _ALLOWED_CN_FORECAST_TERMS, key=len, reverse=True)
    )
)
_CN_NUM_TOKEN = r"[一二两三四五六七八九十百]+"
_FORECAST_HORIZON_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(
        rf"(?:horizon|预测期数|预测步长|预测周期|步长)\s*[:=：为]?\s*(\d+|{_CN_NUM_TOKEN})\s*(?:个)?(?:期|步|天|日|周|月|季度|季|年)?",
        re.IGNORECASE,
    ),
    re.compile(
        rf"(?:未来|后续|往后|向后|下|外推|预测)\s*(\d+|{_CN_NUM_TOKEN})\s*(?:个)?(?:期|步|天|日|周|月|季度|季|年)",
        re.IGNORECASE,
    ),
    re.compile(
        rf"(\d+|{_CN_NUM_TOKEN})\s*(?:个)?(?:期|步)\s*(?:预测|趋势|走势|外推)",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:next|future|horizon)\s+(\d+)\s*(?:periods?|steps?|days?|weeks?|months?|quarters?|years?)?\b",
        re.IGNORECASE,
    ),
    re.compile(r"\b(\d+)\s*(?:periods?|steps?)\b", re.IGNORECASE),
)
_TIME_ASCII_TOKENS: Final[frozenset[str]] = frozenset(
    {
        "date",
        "dt",
        "time",
        "ts",
        "timestamp",
        "datetime",
        "month",
        "ym",
        "yearmonth",
        "week",
        "quarter",
        "qtr",
        "year",
        "day",
        "period",
        "cycle",
        "calendar",
    }
)
_TIME_CN_EXACT: Final[frozenset[str]] = frozenset({"年", "月", "日", "周", "季", "期"})
_TIME_CN_SUBSTRINGS: Final[tuple[str, ...]] = (
    "日期",
    "时间",
    "月份",
    "月度",
    "年月",
    "账期",
    "周期",
    "季度",
    "年份",
    "年度",
    "周次",
    "统计期",
    "期次",
    "时段",
)
_UPSTREAM_AGG_REF_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:前置汇总|上游汇总|当前汇总|汇总结果|上游结果|当前结果|输出结果)"
)
_CN_FRAGMENT_RE: Final[re.Pattern[str]] = re.compile(r"[\u4e00-\u9fff]+")
_DEPARTMENT_REQUEST_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:按|分|各|以)\s*部门|部门\s*(?:维度|分组|汇总|统计|对比)"
)
_DEPARTMENT_COL_HINTS: Final[frozenset[str]] = frozenset(
    {
        "department",
        "department_name",
        "department_id",
        "dept",
        "dept_name",
        "dept_id",
        "org_department",
        "部门",
        "部门名称",
    }
)
_UNMATCHED_PORT_RE: Final[re.Pattern[str]] = re.compile(r"(?:未命中|不命中|\bunmatched\b)", re.IGNORECASE)
_MATCHED_PORT_RE: Final[re.Pattern[str]] = re.compile(r"(?:(?<![未不])命中|\bmatched\b)", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class _StepFieldBinding:
    source_node_id: str | None
    source_port: str
    parent_node: dict[str, Any] | None
    source_person_related: bool
    dimensions: tuple[str, ...]
    measures: tuple[str, ...]
    bound_groups: tuple[str, ...]
    bound_measures: tuple[str, ...]
    bound_agg_op: str
    explicit_field_binding: bool


def _infer_agg_op_explicit(text: str | None) -> str | None:
    if not text:
        return None
    lowered = text.lower()
    if re.search(r"平均|均值|\bavg\b|\bmean\b", lowered):
        return "avg"
    if re.search(r"最大|最高|峰值|\bmax\b", lowered):
        return "max"
    if re.search(r"最小|最低|\bmin\b", lowered):
        return "min"
    if re.search(r"总和|求和|加总|合计|总额|总计|\bsum\b", lowered):
        return "sum"
    if re.search(r"计数|条数|笔数|行数|记录数|\bcount\b", lowered):
        return "count"
    return None


def _trace_node_schema(
    node_id: str,
    *,
    node_by_id: dict[str, dict[str, Any]],
    edges: list[dict[str, Any]],
    source_by_id: dict[str, _AutonomousSourceSpec],
    visited: set[str] | None = None,
) -> tuple[tuple[str, ...], tuple[str, ...], bool]:
    seen = set() if visited is None else set(visited)
    if node_id in seen:
        return (), (), False
    seen.add(node_id)
    if node_id in source_by_id:
        spec = source_by_id[node_id]
        return spec.dimensions, spec.measures, spec.person_related
    node = node_by_id.get(node_id)
    if node is None:
        return (), (), False
    node_type = str(node.get("type") or "")
    raw_cfg = node.get("config")
    cfg: dict[str, Any] = raw_cfg if isinstance(raw_cfg, dict) else {}
    parent_edge = next(
        (
            e
            for e in edges
            if isinstance(e, dict)
            and str(e.get("target") or "") == node_id
            and str(e.get("target_port") or "main") == "main"
        ),
        None,
    )
    up_dims: tuple[str, ...] = ()
    up_measures: tuple[str, ...] = ()
    up_person = False
    if parent_edge is not None and isinstance(parent_edge.get("source"), str):
        up_dims, up_measures, up_person = _trace_node_schema(
            str(parent_edge["source"]),
            node_by_id=node_by_id,
            edges=edges,
            source_by_id=source_by_id,
            visited=seen,
        )
    if node_type == "aggregate":
        groups = tuple(str(g) for g in (cfg.get("groups") or ()) if isinstance(g, str))
        aliases = tuple(
            str(m["alias"])
            for m in (cfg.get("measures") or ())
            if isinstance(m, dict) and isinstance(m.get("alias"), str)
        )
        return groups, aliases, up_person
    if node_type == "window_stats":
        out_col = cfg.get("output_column")
        extra = (str(out_col),) if isinstance(out_col, str) and out_col not in up_measures else ()
        return up_dims, (*up_measures, *extra), up_person
    if node_type == "ts_forecast":
        t_col = cfg.get("time_column")
        v_col = cfg.get("value_column")
        gb = tuple(str(g) for g in (cfg.get("group_by") or ()) if isinstance(g, str))
        fc_dims = (*gb, str(t_col), "record_kind") if isinstance(t_col, str) else (*gb, "record_kind")
        fc_measures = (
            (str(v_col), "forecast_lower", "forecast_upper")
            if isinstance(v_col, str)
            else ("forecast_lower", "forecast_upper")
        )
        return fc_dims, fc_measures, up_person
    return up_dims, up_measures, up_person


def _parse_cn_or_arabic_int(raw: str) -> int | None:
    s = raw.strip()
    if not s:
        return None
    if s.isdigit():
        return int(s)
    digits = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
    if s in digits:
        return digits[s]
    if s == "十":
        return 10
    if "百" in s:
        return None
    if "十" in s:
        left, _, right = s.partition("十")
        tens = 1 if not left else digits.get(left)
        ones = 0 if not right else digits.get(right)
        if tens is None or ones is None:
            return None
        return tens * 10 + ones
    return None


def _extract_forecast_horizon(text: str | None) -> int | None:
    if not text or not text.strip():
        return None
    for pat in _FORECAST_HORIZON_PATTERNS:
        m = pat.search(text)
        if m is not None:
            parsed = _parse_cn_or_arabic_int(m.group(1))
            if parsed is not None:
                return parsed
    return None


def _strip_forecast_horizon_phrases(text: str) -> str:
    cleaned = text
    for pat in _FORECAST_HORIZON_PATTERNS:
        cleaned = pat.sub(";", cleaned)
    return cleaned


def _is_time_column_name(col: str) -> bool:
    trimmed = col.strip()
    if not trimmed:
        return False
    if trimmed in _TIME_CN_EXACT or any(sub in trimmed for sub in _TIME_CN_SUBSTRINGS):
        return True
    camel_split = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", trimmed).lower()
    if camel_split.endswith("_at"):
        return True
    parts = [p for p in re.split(r"[^a-z0-9]+", camel_split) if p]
    return any(p in _TIME_ASCII_TOKENS for p in parts)


def _extract_explicit_time_column(text: str | None, allowed_columns: Sequence[str]) -> str | None:
    if not text or not text.strip() or not allowed_columns:
        return None
    for col in sorted(allowed_columns, key=len, reverse=True):
        esc = re.escape(col)
        flags = re.IGNORECASE if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", col) else 0
        boundary_end = r"(?![A-Za-z0-9_])" if flags else ""
        pat_after = re.compile(
            rf"(?:时间周期列|时间列|周期列)\s*[「『\"'`为是：:= ]*{esc}{boundary_end}",
            flags,
        )
        pat_before = re.compile(
            rf"(?:以|把|将)\s*[「『\"'`]?{esc}{boundary_end}[」』\"'`]?\s*(?:作)?为\s*(?:时间周期列|时间列|周期列)",
            flags,
        )
        if pat_after.search(text) or pat_before.search(text):
            return col
    return None


def _has_department_column(columns: Sequence[str]) -> bool:
    for col in columns:
        lower = col.lower()
        if lower in _DEPARTMENT_COL_HINTS or "department" in lower or "dept" in lower or "部门" in col:
            return True
    return False


def _extract_unmatched_chinese_terms(
    text: str,
    *,
    action_kind: p3.AutonomousActionKind,
    known_columns: Sequence[str],
    ignored_phrases: Sequence[str],
    already_unknown: Sequence[str],
) -> list[str]:
    """白名单放行式检测（按动作类型区分）：遮蔽已精确命中的列名/来源名/节点 ID 并剥离纯语法与操作白名单后，
    凡仍残余的任何中文片段均视作未匹配业务词，阻断静默替换或退化。"""
    masked = text
    for phrase in sorted({*known_columns, *ignored_phrases}, key=len, reverse=True):
        if not phrase:
            continue
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", phrase):
            pat = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(phrase)}(?![A-Za-z0-9_])", re.IGNORECASE)
            masked = pat.sub(";", masked)
        else:
            masked = masked.replace(phrase, ";")

    if action_kind == "add_forecast":
        masked = _strip_forecast_horizon_phrases(masked)
        whitelist_re = _ALLOWED_CN_FORECAST_RE
    elif action_kind == "add_summary":
        whitelist_re = _ALLOWED_CN_SUMMARY_RE
    else:
        whitelist_re = _ALLOWED_CN_COMMON_RE
    stripped = whitelist_re.sub(";", masked)
    unknown_set = {u.lower() for u in already_unknown}
    terms: list[str] = []
    for m in _CN_FRAGMENT_RE.finditer(stripped):
        frag = m.group(0).strip()
        if not frag or frag.lower() in unknown_set:
            continue
        if frag not in terms:
            terms.append(frag)
    return terms


def _find_near_synonym_candidates(term: str, known_columns: Sequence[str]) -> list[str]:
    """检查未精确命中的词项是否局部命中多个近义候选列（如“收入”对应“月度收入/累计收入”）。"""
    low = term.lower()
    if len(low) < 2:
        return []
    matches = [col for col in known_columns if low in col.lower() and col.lower() != low]
    return list(dict.fromkeys(matches))


def _raise_field_clarification(
    message: str,
    *,
    available_dimensions: Sequence[str],
    available_measures: Sequence[str],
    unmatched_terms: Sequence[str] = (),
    source_node_id: str | None = None,
    clarification_question: str | None = None,
) -> None:
    detail: dict[str, JsonValue] = {
        "reason": "autonomous_field_clarification_required",
        "available_dimensions": _jlist(available_dimensions),
        "available_measures": _jlist(available_measures),
    }
    if unmatched_terms:
        detail["unmatched_terms"] = _jlist(unmatched_terms)
    if source_node_id is not None:
        detail["source_node_id"] = source_node_id
    if clarification_question:
        detail["clarification_question"] = clarification_question
    raise AppError(ErrorCode.VALIDATION_FAILED, message, detail=detail)


def _format_available_columns_hint(dimensions: Sequence[str], measures: Sequence[str]) -> str:
    parts: list[str] = []
    if dimensions:
        parts.append(f"可选维度：{', '.join(dimensions)}")
    if measures:
        parts.append(f"可选度量：{', '.join(measures)}")
    return "；".join(parts) if parts else "当前来源无可用可见列"


def _scan_text_for_fields(
    text: str,
    *,
    known_columns: Sequence[str],
    ignored_identifiers: set[str],
    strict_all_ascii: bool,
) -> tuple[list[str], list[str]]:
    col_lookup = {c.lower(): c for c in known_columns}
    matched_positions: list[tuple[int, str]] = []
    for col in known_columns:
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", col):
            pat = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(col)}(?![A-Za-z0-9_])", re.IGNORECASE)
        else:
            pat = re.compile(re.escape(col))
        m = pat.search(text)
        if m is not None:
            matched_positions.append((m.start(), col))
    matched_positions.sort(key=lambda item: (item[0], -len(item[1])))
    mentioned: list[str] = []
    for _, col in matched_positions:
        if col not in mentioned:
            mentioned.append(col)

    unknown: list[str] = []

    def _add_unknown(token: str) -> None:
        if token not in unknown:
            unknown.append(token)

    if _DEPARTMENT_REQUEST_RE.search(text) and not _has_department_column(known_columns):
        _add_unknown("部门")

    for m in _FIELD_CUE_ASCII_RE.finditer(text):
        tok = m.group(1)
        low = tok.lower()
        if low in col_lookup or low in _NON_FIELD_ASCII_TOKENS or low in ignored_identifiers:
            continue
        _add_unknown(tok)

    for m in _CN_EXPLICIT_FIELD_CUE_RE.finditer(text):
        tok = m.group(1).strip()
        if not tok:
            continue
        low = tok.lower()
        if low in col_lookup or low in _NON_FIELD_ASCII_TOKENS or low in ignored_identifiers:
            continue
        _add_unknown(tok)

    if strict_all_ascii:
        for m in _ASCII_TOKEN_RE.finditer(text):
            tok = m.group(0)
            low = tok.lower()
            if low in col_lookup or low in _NON_FIELD_ASCII_TOKENS or low in ignored_identifiers:
                continue
            _add_unknown(tok)

    return mentioned, unknown


def _jlist(items: Sequence[str]) -> list[JsonValue]:
    return list(items)


def _resolve_split_port(
    *,
    explicit_source_port: str | None,
    instruction: str | None,
    goal: str,
    split_node_id: str,
) -> str:
    if explicit_source_port is not None:
        if explicit_source_port not in ("matched", "unmatched"):
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                f"分支节点「{split_node_id}」仅支持 matched / unmatched 输出端口，不支持「{explicit_source_port}」",
                detail={
                    "reason": "autonomous_port_invalid",
                    "source_node_id": split_node_id,
                    "source_port": explicit_source_port,
                    "allowed_ports": _jlist(["matched", "unmatched"]),
                },
            )
        return explicit_source_port

    text = instruction if (instruction and instruction.strip()) else goal
    has_unmatched = bool(_UNMATCHED_PORT_RE.search(text))
    has_matched = bool(_MATCHED_PORT_RE.search(text))
    if has_matched and not has_unmatched:
        return "matched"
    if has_unmatched and not has_matched:
        return "unmatched"
    raise AppError(
        ErrorCode.VALIDATION_FAILED,
        f"上游分支节点「{split_node_id}」包含 matched 与 unmatched 两个输出端口，请显式指定 source_port 后重试",
        detail={
            "reason": "autonomous_port_ambiguous",
            "source_node_id": split_node_id,
            "allowed_ports": _jlist(["matched", "unmatched"]),
        },
    )


def _resolve_step_field_bindings(
    *,
    action_kind: p3.AutonomousActionKind,
    goal: str,
    instruction: str | None,
    nodes: list[dict[str, Any]],
    edges: list[dict[str, Any]],
    canvas_ctx: _AutonomousCanvasContext,
    explicit_source_node_id: str | None = None,
    explicit_source_port: str | None = None,
) -> _StepFieldBinding:
    """按用户显式字段/来源/端口指令执行严格绑定；缺失字段或多来源/多指标/分流歧义一律 422 Fail-Fast。"""
    node_by_id = {str(n["id"]): n for n in nodes if isinstance(n, dict) and isinstance(n.get("id"), str)}
    source_by_id = {s.node_id: s for s in canvas_ctx.source_nodes}
    latest_agg = _find_latest_node_of_types(nodes, {"aggregate"})

    # 收集可忽略的节点标识与来源名称（不误判为未知列名）
    ignored_ids = {nid.lower() for nid in node_by_id}
    for spec in canvas_ctx.source_nodes:
        ignored_ids.add(spec.source_name.lower())

    chosen_node_id: str | None = None
    chosen_port = "output"

    if explicit_source_node_id is not None:
        if explicit_source_node_id not in node_by_id:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                f"指定的来源节点「{explicit_source_node_id}」不存在于当前工作副本中",
                detail={
                    "reason": "autonomous_source_not_found",
                    "source_node_id": explicit_source_node_id,
                    "available_source_node_ids": _jlist([s.node_id for s in canvas_ctx.source_nodes]),
                },
            )
        target_node = node_by_id[explicit_source_node_id]
        chosen_node_id = explicit_source_node_id
        if target_node.get("type") == "split":
            chosen_port = _resolve_split_port(
                explicit_source_port=explicit_source_port,
                instruction=instruction,
                goal=goal,
                split_node_id=explicit_source_node_id,
            )
        elif explicit_source_port is not None and explicit_source_port != "output":
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                f"节点「{explicit_source_node_id}」仅支持 output 输出端口，不支持「{explicit_source_port}」",
                detail={
                    "reason": "autonomous_port_invalid",
                    "source_node_id": explicit_source_node_id,
                    "source_port": explicit_source_port,
                    "allowed_ports": _jlist(["output"]),
                },
            )

    if action_kind in ("profile_schema", "synthesize_findings"):
        fallback_src = chosen_node_id or canvas_ctx.source_node_id
        return _StepFieldBinding(
            source_node_id=fallback_src,
            source_port=chosen_port,
            parent_node=node_by_id.get(fallback_src) if fallback_src is not None else None,
            source_person_related=canvas_ctx.person_related,
            dimensions=canvas_ctx.dimensions,
            measures=canvas_ctx.measures,
            bound_groups=(),
            bound_measures=(),
            bound_agg_op="sum",
            explicit_field_binding=False,
        )

    # 构建当前可选的全部已知列名（若已指定来源则限定在该来源可见列；否则覆盖全部来源列及已有汇总输出别名）
    agg_aliases: list[str] = []
    if latest_agg is not None:
        _, agg_out_measures, _ = _trace_node_schema(
            str(latest_agg["id"]),
            node_by_id=node_by_id,
            edges=edges,
            source_by_id=source_by_id,
        )
        agg_aliases = list(agg_out_measures)

    if chosen_node_id is not None:
        fixed_dims, fixed_measures, _ = _trace_node_schema(
            chosen_node_id,
            node_by_id=node_by_id,
            edges=edges,
            source_by_id=source_by_id,
        )
        all_known_cols: list[str] = list(dict.fromkeys([*fixed_dims, *fixed_measures]))
    else:
        all_known_cols = list(dict.fromkeys([*canvas_ctx.dimensions, *canvas_ctx.measures, *agg_aliases]))

    mentioned_fields: list[str] = []
    unknown_fields: list[str] = []
    explicit_field_binding = False
    has_instruction = bool(instruction and instruction.strip())
    ignored_phrases = [
        *[spec.source_name for spec in canvas_ctx.source_nodes if spec.source_name],
        *list(node_by_id.keys()),
    ]

    def _check_unknown_or_ambiguous(terms: Sequence[str], *, label: str) -> None:
        for term in terms:
            near = _find_near_synonym_candidates(term, all_known_cols)
            if len(near) >= 2:
                raise AppError(
                    ErrorCode.VALIDATION_FAILED,
                    f"{label}中的「{term}」同时接近多个可见字段（{', '.join(near)}），请明确指定具体列名",
                    detail={
                        "reason": "autonomous_field_ambiguous",
                        "ambiguous_term": term,
                        "candidate_fields": _jlist(near),
                        "available_dimensions": _jlist(canvas_ctx.dimensions),
                        "available_measures": _jlist(canvas_ctx.measures),
                    },
                )
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            f"{label}包含当前可见字段中不存在的列名：{', '.join(terms)}，已停止构造错误节点",
            detail={
                "reason": "autonomous_field_not_found",
                "unknown_fields": _jlist(terms),
                "available_dimensions": _jlist(canvas_ctx.dimensions),
                "available_measures": _jlist(canvas_ctx.measures),
            },
        )

    def _check_unmatched_cn_terms(
        text: str,
        *,
        label: str,
        known_cols: Sequence[str],
        avail_dims: Sequence[str],
        avail_measures: Sequence[str],
        src_id: str | None,
    ) -> None:
        cn_terms = _extract_unmatched_chinese_terms(
            text,
            action_kind=action_kind,
            known_columns=known_cols,
            ignored_phrases=ignored_phrases,
            already_unknown=unknown_fields,
        )
        if not cn_terms:
            return
        for term in cn_terms:
            near = _find_near_synonym_candidates(term, known_cols)
            if len(near) >= 2:
                raise AppError(
                    ErrorCode.VALIDATION_FAILED,
                    f"{label}中的业务词「{term}」对应多个候选字段（{', '.join(near)}），请明确指定具体列名",
                    detail={
                        "reason": "autonomous_field_ambiguous",
                        "ambiguous_term": term,
                        "candidate_fields": _jlist(near),
                        "available_dimensions": _jlist(avail_dims),
                        "available_measures": _jlist(avail_measures),
                    },
                )
        hint = _format_available_columns_hint(avail_dims, avail_measures)
        _raise_field_clarification(
            f"{label}包含未精确匹配到可见列名的业务词「{'、'.join(cn_terms)}」，请明确指定列名（{hint}）",
            available_dimensions=avail_dims,
            available_measures=avail_measures,
            unmatched_terms=cn_terms,
            source_node_id=src_id,
        )

    explicit_target_is_agg = (
        explicit_source_node_id is not None
        and (node_by_id.get(explicit_source_node_id) or {}).get("type") == "aggregate"
    )
    explicit_upstream_agg_ref = bool(
        action_kind in ("add_anomaly_check", "add_forecast")
        and has_instruction
        and instruction is not None
        and (explicit_target_is_agg or _UPSTREAM_AGG_REF_RE.search(instruction))
    )
    used_goal_text = False

    if has_instruction and instruction is not None:
        mentioned_fields, unknown_fields = _scan_text_for_fields(
            instruction,
            known_columns=all_known_cols,
            ignored_identifiers=ignored_ids,
            strict_all_ascii=True,
        )
        if unknown_fields:
            _check_unknown_or_ambiguous(unknown_fields, label="步骤指令")
        _check_unmatched_cn_terms(
            instruction,
            label="步骤指令",
            known_cols=all_known_cols,
            avail_dims=canvas_ctx.dimensions,
            avail_measures=canvas_ctx.measures,
            src_id=chosen_node_id,
        )
        if mentioned_fields:
            explicit_field_binding = True

    if not mentioned_fields and not explicit_upstream_agg_ref:
        used_goal_text = True
        goal_mentioned, goal_unknown = _scan_text_for_fields(
            goal,
            known_columns=all_known_cols,
            ignored_identifiers=ignored_ids,
            strict_all_ascii=False,
        )
        if goal_unknown:
            _check_unknown_or_ambiguous(goal_unknown, label="探索目标")
        if goal_mentioned:
            mentioned_fields = goal_mentioned
            explicit_field_binding = True

    # 聚合运算推导与字段绑定严格共用同一语义来源：优先读取步骤指令中的显式聚合词；
    # 若步骤指令未指定聚合词且本次回退使用了 goal，则同步从 goal 推导聚合词与数值聚合必填校验。
    inferred_agg_op = _infer_agg_op_explicit(instruction) if has_instruction else None
    if inferred_agg_op is None and used_goal_text:
        inferred_agg_op = _infer_agg_op_explicit(goal)
    agg_op = inferred_agg_op or "sum"

    # 若未显式指定来源节点，检查文本是否点名单一来源、分流叶子节点与多来源消歧
    if chosen_node_id is None:
        probe_text = instruction if (instruction and instruction.strip()) else goal
        named_sources: list[str] = []
        for spec in canvas_ctx.source_nodes:
            id_pat = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(spec.node_id)}(?![A-Za-z0-9_])", re.IGNORECASE)
            if id_pat.search(probe_text) or (spec.source_name and spec.source_name in probe_text):
                named_sources.append(spec.node_id)
        if len(named_sources) == 1:
            chosen_node_id = named_sources[0]
        elif len(named_sources) > 1:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                f"步骤指令同时提及多个数据来源（{', '.join(named_sources)}），请通过 source_node_id 显式指定唯一来源",
                detail={
                    "reason": "autonomous_source_ambiguous",
                    "candidate_source_node_ids": _jlist(named_sources),
                },
            )

    if chosen_node_id is None:
        outgoing_sources = {str(e.get("source") or "") for e in edges if isinstance(e, dict)}
        leaf_splits = [
            n
            for n in nodes
            if isinstance(n, dict)
            and n.get("type") == "split"
            and isinstance(n.get("id"), str)
            and str(n["id"]) not in outgoing_sources
        ]
        if len(leaf_splits) == 1 and (action_kind == "add_summary" or latest_agg is None):
            split_id = str(leaf_splits[0]["id"])
            chosen_port = _resolve_split_port(
                explicit_source_port=explicit_source_port,
                instruction=instruction,
                goal=goal,
                split_node_id=split_id,
            )
            chosen_node_id = split_id
        elif len(leaf_splits) > 1 and (action_kind == "add_summary" or latest_agg is None):
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "工作副本存在多个待分支节点，请显式指定 source_node_id 与 source_port",
                detail={
                    "reason": "autonomous_source_ambiguous",
                    "candidate_source_node_ids": _jlist([str(n["id"]) for n in leaf_splits]),
                },
            )

    if chosen_node_id is None:
        if len(canvas_ctx.source_nodes) == 1:
            chosen_node_id = canvas_ctx.source_nodes[0].node_id
        elif len(canvas_ctx.source_nodes) > 1:
            if mentioned_fields:
                matching = [
                    spec
                    for spec in canvas_ctx.source_nodes
                    if set(mentioned_fields).issubset(set(spec.dimensions) | set(spec.measures))
                ]
                if len(matching) == 1:
                    chosen_node_id = matching[0].node_id
                elif len(matching) > 1:
                    raise AppError(
                        ErrorCode.VALIDATION_FAILED,
                        "画布包含多个拥有相同目标字段的来源节点，请通过 source_node_id 显式指定目标来源",
                        detail={
                            "reason": "autonomous_source_ambiguous",
                            "candidate_source_node_ids": _jlist([spec.node_id for spec in matching]),
                            "mentioned_fields": _jlist(mentioned_fields),
                        },
                    )
                else:
                    raise AppError(
                        ErrorCode.VALIDATION_FAILED,
                        f"未找到同时包含字段 {', '.join(mentioned_fields)} 的单一数据来源，请显式指定来源或先关联数据",
                        detail={
                            "reason": "autonomous_field_not_found",
                            "mentioned_fields": _jlist(mentioned_fields),
                            "candidate_source_node_ids": _jlist([spec.node_id for spec in canvas_ctx.source_nodes]),
                        },
                    )
            elif action_kind in ("add_anomaly_check", "add_forecast") and latest_agg is not None:
                chosen_node_id = str(latest_agg["id"])
            else:
                raise AppError(
                    ErrorCode.VALIDATION_FAILED,
                    "当前画布包含多个数据来源，请通过 source_node_id 或显式字段指明本次探索的目标来源",
                    detail={
                        "reason": "autonomous_source_ambiguous",
                        "candidate_source_node_ids": _jlist([spec.node_id for spec in canvas_ctx.source_nodes]),
                    },
                )

    if chosen_node_id is None:
        raise AppError(ErrorCode.VALIDATION_FAILED, "工作副本缺少可用数据来源节点，无法追加分析步骤")

    if (
        explicit_source_port is not None
        and node_by_id[chosen_node_id].get("type") != "split"
        and explicit_source_port != "output"
    ):
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            f"节点「{chosen_node_id}」仅支持 output 输出端口，不支持「{explicit_source_port}」",
            detail={
                "reason": "autonomous_port_invalid",
                "source_node_id": chosen_node_id,
                "source_port": explicit_source_port,
                "allowed_ports": _jlist(["output"]),
            },
        )

    chosen_dims, chosen_measures, chosen_person = _trace_node_schema(
        chosen_node_id,
        node_by_id=node_by_id,
        edges=edges,
        source_by_id=source_by_id,
    )
    chosen_all = set(chosen_dims) | set(chosen_measures)

    # 当未在步骤指令中点名字段（且非显式承接上游汇总结果），回退读取探索目标 goal 时，
    # 使用与字段扫描一致的 all_known_cols 对 goal 执行白名单残余中文业务词检测，
    # 阻断“步骤指令仅写‘做异常检测’而 goal 点名中文业务词时静默错绑上游指标”。
    if used_goal_text and goal.strip():
        _check_unmatched_cn_terms(
            goal,
            label="探索目标",
            known_cols=all_known_cols,
            avail_dims=chosen_dims,
            avail_measures=list(dict.fromkeys([*chosen_measures, *agg_aliases])),
            src_id=chosen_node_id,
        )

    missing_fields = [f for f in mentioned_fields if f not in chosen_all and f not in agg_aliases]
    if missing_fields:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            f"目标来源节点「{chosen_node_id}」不包含字段 {', '.join(missing_fields)}",
            detail={
                "reason": "autonomous_field_not_found",
                "source_node_id": chosen_node_id,
                "unknown_fields": _jlist(missing_fields),
                "available_dimensions": _jlist(chosen_dims),
                "available_measures": _jlist(chosen_measures),
            },
        )

    mentioned_dims = tuple(f for f in mentioned_fields if f in chosen_dims)
    mentioned_measures = tuple(f for f in mentioned_fields if f in chosen_measures)
    mentioned_agg_aliases = tuple(f for f in mentioned_fields if f in agg_aliases and f not in mentioned_measures)

    if action_kind == "add_summary":
        if not explicit_field_binding:
            hint = _format_available_columns_hint(chosen_dims, chosen_measures)
            _raise_field_clarification(
                f"汇总步骤未明确指定可见的维度列或度量列，系统不会自动代选首个字段，请澄清目标列名（{hint}）",
                available_dimensions=chosen_dims,
                available_measures=chosen_measures,
                source_node_id=chosen_node_id,
            )
        bound_groups = mentioned_dims
        bound_measures = mentioned_measures
        if not bound_groups and not bound_measures:
            hint = _format_available_columns_hint(chosen_dims, chosen_measures)
            _raise_field_clarification(
                f"汇总指令未匹配到当前来源的有效维度或度量列，请明确指定列名（{hint}）",
                available_dimensions=chosen_dims,
                available_measures=chosen_measures,
                source_node_id=chosen_node_id,
            )
        is_person_summary = chosen_person or canvas_ctx.person_related
        if not is_person_summary and not bound_measures and inferred_agg_op in ("avg", "max", "min", "sum"):
            hint = _format_available_columns_hint(chosen_dims, chosen_measures)
            _raise_field_clarification(
                f"汇总指令指定了数值聚合方式（{agg_op}），但未明确目标度量列名，请澄清度量列（{hint}）",
                available_dimensions=chosen_dims,
                available_measures=chosen_measures,
                source_node_id=chosen_node_id,
            )
        return _StepFieldBinding(
            source_node_id=chosen_node_id,
            source_port=chosen_port,
            parent_node=node_by_id.get(chosen_node_id),
            source_person_related=is_person_summary,
            dimensions=chosen_dims,
            measures=chosen_measures,
            bound_groups=bound_groups,
            bound_measures=bound_measures,
            bound_agg_op=agg_op,
            explicit_field_binding=True,
        )

    candidate_metrics = list(dict.fromkeys([*mentioned_measures, *mentioned_agg_aliases]))
    if len(candidate_metrics) > 1:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            f"当前步骤仅支持单一数值指标列，检测到多个候选字段（{', '.join(candidate_metrics)}），请仅指定一个指标列",
            detail={
                "reason": "autonomous_field_ambiguous",
                "candidate_fields": _jlist(candidate_metrics),
            },
        )

    parent_node: dict[str, Any] | None = None
    parent_port = chosen_port
    target_metric: str | None = None
    is_person = chosen_person or canvas_ctx.person_related

    if len(candidate_metrics) == 1:
        req_metric = candidate_metrics[0]
        matched_agg_alias: str | None = None
        if explicit_source_node_id is None and latest_agg is not None:
            raw_agg_cfg = latest_agg.get("config")
            agg_measures_cfg = raw_agg_cfg.get("measures") if isinstance(raw_agg_cfg, dict) else None
            raw_agg_groups = raw_agg_cfg.get("groups") if isinstance(raw_agg_cfg, dict) else None
            agg_groups_set = {str(g) for g in (raw_agg_groups or ()) if isinstance(g, str)}
            for m_item in agg_measures_cfg or ():
                if not isinstance(m_item, dict):
                    continue
                alias = m_item.get("alias")
                col = m_item.get("column")
                if isinstance(alias, str) and (
                    alias == req_metric or (col == req_metric and set(mentioned_dims).issubset(agg_groups_set))
                ):
                    matched_agg_alias = alias
                    break
        if matched_agg_alias is not None and latest_agg is not None:
            parent_node = latest_agg
            parent_port = "output"
            target_metric = matched_agg_alias
        elif not is_person and req_metric in chosen_measures:
            parent_node = node_by_id.get(chosen_node_id)
            parent_port = chosen_port
            target_metric = req_metric
        elif is_person:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                f"涉人来源禁止直接对未汇总明细字段「{req_metric}」执行窗口监测，请先追加受保护汇总步骤",
                detail={"reason": "person_detail_forbidden", "requested_field": req_metric},
            )
        else:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                f"目标节点不包含可计算的数值指标列「{req_metric}」",
                detail={
                    "reason": "autonomous_field_not_found",
                    "unknown_fields": _jlist([req_metric]),
                    "available_measures": _jlist(chosen_measures),
                },
            )
    else:
        # 未显式点名指标列时，仅允许确定性承接唯一输出指标的上游汇总节点；绝不回落到原始表首个度量或首个维度。
        candidate_agg_node: dict[str, Any] | None = None
        if explicit_source_node_id is not None:
            target_node_obj = node_by_id.get(chosen_node_id)
            if target_node_obj is not None and target_node_obj.get("type") == "aggregate":
                candidate_agg_node = target_node_obj
        elif latest_agg is not None:
            candidate_agg_node = latest_agg

        if candidate_agg_node is not None:
            agg_out_aliases = _measures_from_aggregate_node(candidate_agg_node)
            if len(agg_out_aliases) == 1:
                parent_node = candidate_agg_node
                parent_port = "output"
                target_metric = agg_out_aliases[0]
            elif len(agg_out_aliases) > 1:
                raise AppError(
                    ErrorCode.VALIDATION_FAILED,
                    f"上游汇总节点包含多个输出指标（{', '.join(agg_out_aliases)}），请明确指定目标指标列名",
                    detail={
                        "reason": "autonomous_field_ambiguous",
                        "candidate_fields": _jlist(agg_out_aliases),
                        "available_dimensions": _jlist(chosen_dims),
                        "available_measures": _jlist(agg_out_aliases),
                    },
                )

        if target_metric is None:
            available_m = list(dict.fromkeys([*chosen_measures, *agg_aliases]))
            hint = _format_available_columns_hint(chosen_dims, available_m)
            _raise_field_clarification(
                f"异常检测或趋势预测步骤必须明确目标数值指标列（或先构造单一指标汇总节点），系统不会自动代选首个字段（{hint}）",
                available_dimensions=chosen_dims,
                available_measures=available_m,
                source_node_id=chosen_node_id,
            )

    return _StepFieldBinding(
        source_node_id=chosen_node_id,
        source_port=parent_port,
        parent_node=parent_node,
        source_person_related=is_person,
        dimensions=chosen_dims,
        measures=chosen_measures,
        bound_groups=mentioned_dims,
        bound_measures=(target_metric,) if target_metric is not None else (),
        bound_agg_op=agg_op,
        explicit_field_binding=bool(candidate_metrics) or explicit_field_binding,
    )


def _apply_exploration_step(
    *,
    working_plan: dict[str, Any],
    action_kind: p3.AutonomousActionKind,
    step_no: int,
    goal: str,
    instruction: str | None,
    canvas_ctx: _AutonomousCanvasContext,
    effective_ceiling: DatasetModelAccessLevel,
    explicit_source_node_id: str | None = None,
    explicit_source_port: str | None = None,
) -> tuple[dict[str, Any], str, list[p3.AutonomousFindingItem], dict[str, Any]]:
    """在独立工作副本上执行单步确定性结构探索并生成严格认识论分类发现（绝不修改正式画布）。"""
    plan_after = copy.deepcopy(working_plan)
    nodes: list[dict[str, Any]] = list(plan_after.get("nodes") or [])
    edges: list[dict[str, Any]] = list(plan_after.get("edges") or [])
    plan_after["schema_version"] = 2
    plan_after["nodes"] = nodes
    plan_after["edges"] = edges
    positions = _ensure_positions(plan_after)

    existing_node_ids = {str(n["id"]) for n in nodes if isinstance(n, dict) and isinstance(n.get("id"), str)}
    existing_edge_ids = {str(e["id"]) for e in edges if isinstance(e, dict) and isinstance(e.get("id"), str)}
    latest_agg = _find_latest_node_of_types(nodes, {"aggregate"})
    latest_analytical = _find_latest_node_of_types(
        nodes, {"ts_forecast", "window_stats", "aggregate", "sort", "dataset", "excel"}
    )
    node_by_id = {str(n["id"]): n for n in nodes if isinstance(n, dict) and isinstance(n.get("id"), str)}
    source_by_id = {s.node_id: s for s in canvas_ctx.source_nodes}

    binding = _resolve_step_field_bindings(
        action_kind=action_kind,
        goal=goal,
        instruction=instruction,
        nodes=nodes,
        edges=edges,
        canvas_ctx=canvas_ctx,
        explicit_source_node_id=explicit_source_node_id,
        explicit_source_port=explicit_source_port,
    )
    source_node_id = binding.source_node_id
    source_port = binding.source_port

    ceiling_zh = model_access_label_zh(effective_ceiling)
    dims = binding.dimensions
    measures = binding.measures
    instruction_suffix = f"（结合指令：{instruction[:80]}）" if instruction else ""

    findings: list[p3.AutonomousFindingItem] = []
    added_node_id: str | None = None
    summary: str
    extra_evidence: dict[str, Any] = {}

    if action_kind == "profile_schema":
        summary = (
            f"已完成画布结构盘点（仅元数据盘点，尚未执行数据节点）：识别 {canvas_ctx.source_count} 个受权来源、"
            f"{len(dims)} 个维度列与 {len(measures)} 个度量列（模型访问上限：{ceiling_zh}）"
        )
        findings.append(
            p3.AutonomousFindingItem(
                category="fact",
                title="画布输入结构已核验（尚未执行计算）",
                detail=(
                    f"工作副本基于正式画布第 {canvas_ctx.canvas.version} 版拷贝，"
                    f"包含 {len(nodes)} 个节点、{len(edges)} 条连线、"
                    f"{len(dims)} 个可见维度与 {len(measures)} 个可见度量；本步骤仅盘点元数据，尚未执行任何计算节点。"
                ),
                evidence_node_id=source_node_id,
                confidence="high",
                execution_verified=False,
            )
        )
        if canvas_ctx.person_related:
            findings.append(
                p3.AutonomousFindingItem(
                    category="limitation",
                    title="涉人数据隐私保护约束",
                    detail=(
                        f"检测到涉人来源，模型访问上限已锁定为「{ceiling_zh}」，"
                        "自主探索步骤仅构造受保护汇总分支，绝不外发或展示人员明细行。"
                    ),
                    evidence_node_id=source_node_id,
                    confidence="high",
                    execution_verified=False,
                )
            )
        else:
            findings.append(
                p3.AutonomousFindingItem(
                    category="limitation",
                    title="未执行实时计算前的口径边界",
                    detail=(
                        f"当前步骤仅基于受权元数据与画布拓扑完成盘点（模型访问上限：{ceiling_zh}），"
                        "工作副本节点尚未执行且不产生统计发现；具体业务数值须在运行受权节点并核对口径后确认。"
                    ),
                    evidence_node_id=source_node_id,
                    confidence="medium",
                    execution_verified=False,
                )
            )

    elif action_kind == "add_summary":
        if source_node_id is None:
            raise AppError(ErrorCode.VALIDATION_FAILED, "工作副本缺少可用数据来源节点，无法追加汇总步骤")
        added_node_id = _next_unique_key(existing_node_ids, "auto_agg", step_no)
        edge_id = _next_unique_key(existing_edge_ids, "auto_edge", step_no)

        groups = list(binding.bound_groups)
        agg_op = binding.bound_agg_op
        agg_measures: list[dict[str, Any]]
        if binding.source_person_related:
            agg_measures = [{"op": "distinct_person", "column": None, "alias": "person_count"}]
            measure_desc = "去重人数（person_count）"
        elif binding.bound_measures:
            if agg_op == "count":
                agg_measures = [{"op": "count", "column": None, "alias": "row_count"}]
                measure_desc = "记录计数（row_count）"
            else:
                agg_measures = [
                    {"op": agg_op, "column": m_col, "alias": f"{m_col}_{agg_op}"} for m_col in binding.bound_measures
                ]
                measure_desc = "、".join(f"{m_col}({agg_op})" for m_col in binding.bound_measures)
        else:
            agg_measures = [{"op": "count", "column": None, "alias": "row_count"}]
            measure_desc = "记录计数（row_count）"

        nodes.append(
            {
                "id": added_node_id,
                "type": "aggregate",
                "label": "自主汇总分析",
                "config_version": 1,
                "config": {
                    "groups": groups,
                    "measures": agg_measures,
                    "display": "table",
                },
            }
        )
        edges.append(
            {
                "id": edge_id,
                "source": source_node_id,
                "source_port": source_port,
                "target": added_node_id,
                "target_port": "main",
                "ordinal": 0,
            }
        )
        positions[added_node_id] = {"x": 80 + len(nodes) * 220, "y": 140}
        group_desc = f"按「{'、'.join(groups)}」分组" if groups else "全局汇总"
        summary = (
            f"已在工作副本配置汇总节点 {added_node_id}（尚未执行，{group_desc}，度量：{measure_desc}）"
            f"{instruction_suffix}"
        )
        findings.append(
            p3.AutonomousFindingItem(
                category="fact",
                title="工作副本已配置分组汇总节点（尚未执行）",
                detail=(
                    f"围绕目标「{goal[:80]}」在工作副本新增汇总节点 {added_node_id}（尚未执行数据计算），"
                    f"配置为{group_desc}计算{measure_desc}；须应用到个人草稿并在画布运行后才会产出真实统计结果。"
                ),
                evidence_node_id=added_node_id,
                confidence="high",
                execution_verified=False,
            )
        )
        findings.append(
            p3.AutonomousFindingItem(
                category="hypothesis",
                title="待验证的业务头部集中假设",
                detail=(
                    f"初步假设：{group_desc}后的核心指标可能集中在少数关键分组；"
                    "当前节点尚未执行，该判断仅为探索假设，须执行节点并复核汇总事实后确认。"
                ),
                evidence_node_id=added_node_id,
                confidence="low",
                execution_verified=False,
            )
        )

    elif action_kind == "add_anomaly_check":
        parent_node = binding.parent_node
        parent_edge_port = source_port
        if parent_node is None or not binding.bound_measures:
            hint = _format_available_columns_hint(dims, measures)
            _raise_field_clarification(
                f"异常检测步骤必须绑定明确的数值指标列（{hint}）",
                available_dimensions=dims,
                available_measures=measures,
                source_node_id=source_node_id,
            )
            raise AssertionError("unreachable")

        parent_id = str(parent_node["id"])
        target_measure = binding.bound_measures[0]
        added_node_id = _next_unique_key(existing_node_ids, "auto_anom", step_no)
        edge_id = _next_unique_key(existing_edge_ids, "auto_edge", step_no)

        nodes.append(
            {
                "id": added_node_id,
                "type": "window_stats",
                "label": "自主异常分位监测",
                "config_version": 1,
                "config": {
                    "metric": "percent_rank",
                    "value_column": target_measure,
                    "descending": True,
                    "output_column": f"{target_measure}_pct_rank",
                },
            }
        )
        detail_text = (
            f"基于上游节点 {parent_id} 的数值列「{target_measure}」配置降序百分位排名节点 {added_node_id}"
            "（尚未执行计算），暂未产出真实异常统计结果，须应用到个人草稿并运行画布后核验高位离群切片。"
        )

        edges.append(
            {
                "id": edge_id,
                "source": parent_id,
                "source_port": parent_edge_port,
                "target": added_node_id,
                "target_port": "main",
                "ordinal": 0,
            }
        )
        positions[added_node_id] = {"x": 80 + len(nodes) * 220, "y": 220}
        summary = (
            f"已在工作副本配置异常监测节点 {added_node_id}（尚未执行，目标列：{target_measure}）{instruction_suffix}"
        )
        findings.append(
            p3.AutonomousFindingItem(
                category="fact",
                title="工作副本已配置高位异常分位筛查节点（尚未执行）",
                detail=detail_text,
                evidence_node_id=added_node_id,
                confidence="high",
                execution_verified=False,
            )
        )
        findings.append(
            p3.AutonomousFindingItem(
                category="hypothesis",
                title="异常峰值可能由结构性波动或口径变更导致",
                detail=(
                    "待核实假设：执行节点后若检出位于最高分位的异常记录，可能源自短期促销、区域集中或统计口径变化，"
                    "须运行节点并由人工核查原始来源。"
                ),
                evidence_node_id=added_node_id,
                confidence="low",
                execution_verified=False,
            )
        )

    elif action_kind == "add_forecast":
        parent_node = binding.parent_node
        parent_edge_port = source_port
        if parent_node is None or not binding.bound_measures:
            hint = _format_available_columns_hint(dims, measures)
            _raise_field_clarification(
                f"时间序列预测步骤必须绑定明确的数值指标列、时间列与预测周期（{hint}）",
                available_dimensions=dims,
                available_measures=measures,
                source_node_id=source_node_id,
            )
            raise AssertionError("unreachable")

        parent_id = str(parent_node["id"])
        parent_dims, parent_measures, parent_person = _trace_node_schema(
            parent_id,
            node_by_id=node_by_id,
            edges=edges,
            source_by_id=source_by_id,
        )
        if binding.source_person_related or parent_person or canvas_ctx.person_related:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "涉人数据（含已保护涉人汇总）禁止执行时间序列预测，请使用非涉人业务数据源",
                detail={"reason": "person_forecast_forbidden", "source_node_id": parent_id},
            )

        target_measure = binding.bound_measures[0]
        parent_all_cols = list(dict.fromkeys([*parent_dims, *parent_measures]))
        parent_hint = _format_available_columns_hint(parent_dims, parent_measures)

        # 1. 解析并绑定真实预测时间列（严禁退化为无时间列的移动平均窗口节点）
        explicit_time_col = _extract_explicit_time_column(
            instruction, parent_all_cols
        ) or _extract_explicit_time_column(goal, parent_all_cols)
        time_column: str | None = None
        group_by: list[str] = []

        if explicit_time_col is not None:
            if explicit_time_col == target_measure:
                raise AppError(
                    ErrorCode.VALIDATION_FAILED,
                    f"时间周期列「{explicit_time_col}」不能与预测数值列相同，请分别指定时间列与指标列",
                    detail={
                        "reason": "autonomous_field_clarification_required",
                        "available_dimensions": _jlist(parent_dims),
                        "available_measures": _jlist(parent_measures),
                        "source_node_id": parent_id,
                    },
                )
            time_column = explicit_time_col
            group_by = [d for d in binding.bound_groups if d != time_column and d in parent_dims]
        else:
            missing_mentioned_dims = [d for d in binding.bound_groups if d not in parent_dims]
            if missing_mentioned_dims:
                raise AppError(
                    ErrorCode.VALIDATION_FAILED,
                    f"上游节点「{parent_id}」不包含所指定的维度列：{', '.join(missing_mentioned_dims)}",
                    detail={
                        "reason": "autonomous_field_not_found",
                        "source_node_id": parent_id,
                        "unknown_fields": _jlist(missing_mentioned_dims),
                        "available_dimensions": _jlist(parent_dims),
                        "available_measures": _jlist(parent_measures),
                    },
                )
            mentioned_parent_dims = [d for d in binding.bound_groups if d in parent_dims]
            if mentioned_parent_dims:
                time_candidates = [d for d in mentioned_parent_dims if _is_time_column_name(d)]
                if len(time_candidates) == 1:
                    time_column = time_candidates[0]
                    group_by = [d for d in mentioned_parent_dims if d != time_column]
                elif len(time_candidates) > 1:
                    raise AppError(
                        ErrorCode.VALIDATION_FAILED,
                        f"时间序列预测检测到多个候选时间列（{', '.join(time_candidates)}），请明确指定唯一的时间周期列",
                        detail={
                            "reason": "autonomous_field_ambiguous",
                            "candidate_fields": _jlist(time_candidates),
                            "available_dimensions": _jlist(parent_dims),
                            "available_measures": _jlist(parent_measures),
                            "source_node_id": parent_id,
                        },
                    )
                else:
                    _raise_field_clarification(
                        f"时间序列预测必须绑定明确的时间周期列，已提及的维度（{', '.join(mentioned_parent_dims)}）"
                        f"并非时间列；系统不会用无时间列的移动平均冒充预测（{parent_hint}）",
                        available_dimensions=parent_dims,
                        available_measures=parent_measures,
                        source_node_id=parent_id,
                    )
            elif parent_node.get("type") == "aggregate":
                agg_time_candidates = [d for d in parent_dims if _is_time_column_name(d)]
                if len(agg_time_candidates) == 1:
                    time_column = agg_time_candidates[0]
                    group_by = [d for d in parent_dims if d != time_column]
                elif len(agg_time_candidates) > 1:
                    raise AppError(
                        ErrorCode.VALIDATION_FAILED,
                        f"上游汇总节点包含多个候选时间列（{', '.join(agg_time_candidates)}），"
                        "请明确指定唯一的时间周期列",
                        detail={
                            "reason": "autonomous_field_ambiguous",
                            "candidate_fields": _jlist(agg_time_candidates),
                            "available_dimensions": _jlist(parent_dims),
                            "available_measures": _jlist(parent_measures),
                            "source_node_id": parent_id,
                        },
                    )
                else:
                    _raise_field_clarification(
                        "上游汇总节点不包含可识别的时间周期列，禁止用无时间列的移动平均冒充预测；"
                        f"请先按时间列汇总或在指令中明确指定时间列（{parent_hint}）",
                        available_dimensions=parent_dims,
                        available_measures=parent_measures,
                        source_node_id=parent_id,
                    )
            else:
                _raise_field_clarification(
                    "时间序列预测必须明确绑定时间周期列（如按 month 预测），"
                    f"系统不会从原始来源自动代选时间列或用移动平均冒充预测（{parent_hint}）",
                    available_dimensions=parent_dims,
                    available_measures=parent_measures,
                    source_node_id=parent_id,
                )

        if time_column is None:
            raise AssertionError("unreachable")
        if len(group_by) > 6:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                f"时间序列预测最多支持 6 个分组维度，当前指定了 {len(group_by)} 个",
                detail={"reason": "autonomous_forecast_too_many_groups", "group_by": _jlist(group_by)},
            )

        # 2. 解析并强校验预测周期/步长（horizon: 1..36）
        horizon = _extract_forecast_horizon(instruction)
        if horizon is None:
            horizon = _extract_forecast_horizon(goal)
        if horizon is None:
            _raise_field_clarification(
                "时间序列预测必须明确预测周期/步长（1–36 期，例如「未来 3 期」或「horizon=4」），"
                f"系统不会隐式代填默认步长或用移动平均冒充预测（{parent_hint}）",
                available_dimensions=parent_dims,
                available_measures=parent_measures,
                source_node_id=parent_id,
            )
            raise AssertionError("unreachable")
        if not (1 <= horizon <= 36):
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                f"时间序列预测步长（{horizon} 期）超出允许范围（1–36 期），请调整预测周期后重试",
                detail={"reason": "autonomous_forecast_horizon_out_of_range", "horizon": horizon},
            )

        method_probe = f"{instruction or ''} {goal}"
        forecast_method = (
            "moving_avg"
            if ("移动平均" in method_probe or re.search(r"\bmoving_avg\b", method_probe, re.IGNORECASE))
            else "holt_linear"
        )
        method_zh = "移动平均" if forecast_method == "moving_avg" else "Holt 线性平滑"

        added_node_id = _next_unique_key(existing_node_ids, "auto_fcst", step_no)
        edge_id = _next_unique_key(existing_edge_ids, "auto_edge", step_no)

        forecast_config: dict[str, Any] = {
            "time_column": time_column,
            "value_column": target_measure,
            "group_by": group_by,
            "method": forecast_method,
            "horizon": horizon,
            "confidence_level": 0.95,
        }
        if forecast_method == "holt_linear":
            forecast_config["alpha"] = 0.4
            forecast_config["beta"] = 0.2
        else:
            forecast_config["window"] = 3

        forecast_node_dict: dict[str, Any] = {
            "id": added_node_id,
            "type": "ts_forecast",
            "label": "自主时间序列预测",
            "config_version": 1,
            "config": forecast_config,
        }
        TsForecastNode.model_validate(forecast_node_dict)
        nodes.append(forecast_node_dict)

        group_desc_fc = f"，分组「{'、'.join(group_by)}」" if group_by else ""
        trend_detail = (
            f"基于上游节点 {parent_id} 在工作副本配置真实时间序列预测节点 {added_node_id}（尚未执行计算）："
            f"时间列「{time_column}」、预测指标「{target_measure}」{group_desc_fc}、"
            f"方法「{method_zh}」、外推未来 {horizon} 期；"
            "须应用到个人草稿并运行画布后才会产出预测值、回测误差与置信区间。"
        )

        edges.append(
            {
                "id": edge_id,
                "source": parent_id,
                "source_port": parent_edge_port,
                "target": added_node_id,
                "target_port": "main",
                "ordinal": 0,
            }
        )
        positions[added_node_id] = {"x": 80 + len(nodes) * 220, "y": 300}
        summary = (
            f"已在工作副本配置时间序列预测节点 {added_node_id}（尚未执行，时间列：{time_column}，"
            f"指标：{target_measure}{group_desc_fc}，未来 {horizon} 期）{instruction_suffix}"
        )
        findings.append(
            p3.AutonomousFindingItem(
                category="fact",
                title="工作副本已配置时间序列预测节点（尚未执行）",
                detail=trend_detail,
                evidence_node_id=added_node_id,
                confidence="high",
                execution_verified=False,
            )
        )
        findings.append(
            p3.AutonomousFindingItem(
                category="limitation",
                title="时间序列预测适用边界与待执行说明",
                detail=(
                    "当前仅完成工作副本预测节点配置而尚未实际执行计算；运行后预测结果仍基于历史水平与趋势外推，"
                    "无法预知突发外生冲击，且短序列或独立回测点不足时将置空置信区间而绝不伪造区间。"
                ),
                evidence_node_id=added_node_id,
                confidence="high",
                execution_verified=False,
            )
        )
        extra_evidence.update(
            {
                "bound_time_column": time_column,
                "bound_forecast_group_by": group_by,
                "bound_forecast_horizon": horizon,
                "bound_forecast_method": forecast_method,
            }
        )

    else:
        parent_id = str(latest_analytical["id"]) if latest_analytical is not None else source_node_id
        already_has_output = any(isinstance(n, dict) and n.get("type") == "output" for n in nodes)
        if parent_id is not None and not already_has_output and not (canvas_ctx.person_related and latest_agg is None):
            added_node_id = _next_unique_key(existing_node_ids, "auto_out", step_no)
            edge_id = _next_unique_key(existing_edge_ids, "auto_edge", step_no)
            nodes.append(
                {
                    "id": added_node_id,
                    "type": "output",
                    "label": "自主探索结果展示",
                    "config_version": 1,
                    "config": {"display": "table"},
                }
            )
            edges.append(
                {
                    "id": edge_id,
                    "source": parent_id,
                    "source_port": "output",
                    "target": added_node_id,
                    "target_port": "main",
                    "ordinal": 0,
                }
            )
            positions[added_node_id] = {"x": 80 + len(nodes) * 220, "y": 140}
        evidence_anchor = added_node_id or parent_id
        summary = (
            f"已完成工作副本阶段性规划汇总与核查建议（共 {len(nodes)} 个节点，新增节点尚未执行）{instruction_suffix}"
        )
        findings.append(
            p3.AutonomousFindingItem(
                category="fact",
                title="工作副本与正式画布保持严格隔离（节点尚未执行）",
                detail=(
                    f"当前工作副本共包含 {len(nodes)} 个节点与 {len(edges)} 条连线，"
                    f"正式画布仍保持第 {canvas_ctx.canvas.version} 版未改动；"
                    "所有新增探索节点当前仅完成配置、尚未执行计算。"
                ),
                evidence_node_id=evidence_anchor,
                confidence="high",
                execution_verified=False,
            )
        )
        findings.append(
            p3.AutonomousFindingItem(
                category="recommendation",
                title="核查配置后写入个人草稿并运行节点验收",
                detail=(
                    "建议逐一核查工作副本新增的汇总、异常与预测节点配置，确认口径无误后执行「写入个人草稿」，"
                    "再在正式画布编辑器中实际运行节点获取统计结果并显式保存。"
                ),
                evidence_node_id=evidence_anchor,
                confidence="high",
                execution_verified=False,
            )
        )
        findings.append(
            p3.AutonomousFindingItem(
                category="limitation",
                title="未执行节点计算边界说明",
                detail=(
                    f"本次探索受租户预算与「{ceiling_zh}」模型访问上限约束；当前步骤仅修改工作副本节点定义而未执行真实数据计算，"
                    "因此不产出真实统计发现；步骤 Token 与费用已按核准模型网关实际返回计量核算。"
                ),
                evidence_node_id=evidence_anchor,
                confidence="high",
                execution_verified=False,
            )
        )

    # 严格核验生成后的工作副本仍为合法 v2 计划结构，防止损坏草稿。
    Plan.model_validate(plan_after)

    evidence: dict[str, Any] = {
        "action_kind": action_kind,
        "added_node_id": added_node_id,
        "node_count_before": len(working_plan.get("nodes") or []),
        "node_count_after": len(nodes),
        "model_access_level_ceiling": effective_ceiling.value,
        "bound_source_node_id": binding.source_node_id,
        "bound_source_port": binding.source_port,
        "bound_groups": list(binding.bound_groups),
        "bound_measures": list(binding.bound_measures),
        "bound_agg_op": binding.bound_agg_op,
        "person_related": canvas_ctx.person_related,
        "nodes_executed": False,
        "execution_status": "plan_only_unexecuted",
        "tokens_accounting_mode": "actual",
        "step_findings": [item.model_dump(mode="json") for item in findings],
        **extra_evidence,
    }
    return plan_after, summary[:500], findings, evidence


_KEY_ASCII_TOKENS: Final[frozenset[str]] = frozenset(
    {
        "id",
        "uid",
        "uuid",
        "no",
        "num",
        "code",
        "key",
        "sn",
        "seq",
        "serial",
        "batch",
        "record",
        "collect",
    }
)
_KEY_ASCII_SUFFIXES: Final[tuple[str, ...]] = ("_id", "_no", "_code", "_key", "_sn", "_seq", "_uuid")
_KEY_CN_SUBSTRINGS: Final[tuple[str, ...]] = ("编号", "单号", "流水号", "主键", "序号", "凭证号", "批次号")
_GOAL_INTENT_RULES: Final[tuple[tuple[AutonomousGoalIntentCode, re.Pattern[str]], ...]] = (
    ("deduplicate", re.compile(r"去重|判重|重复|唯一|\bdedup\b|\bdeduplicate\b", re.IGNORECASE)),
    ("filter", re.compile(r"筛选|过滤|只看|仅看|排除|\bfilter\b", re.IGNORECASE)),
    (
        "summary",
        re.compile(
            r"汇总|聚合|分组|平均|均价|均值|总和|求和|合计|总额|计数|人数|分布|对比|比较|占比|统计"
            r"|\bsummary\b|\bavg\b|\bsum\b|\bcount\b|\bgroup\b",
            re.IGNORECASE,
        ),
    ),
    (
        "anomaly",
        re.compile(
            r"异常|离群|峰值|波动|突增|骤降|骤增|下跌|下降|上涨|分位|排查|\banomaly\b|\boutlier\b|\bspike\b",
            re.IGNORECASE,
        ),
    ),
    (
        "forecast",
        re.compile(
            r"预测|趋势|走势|外推|未来\s*\d|未来[一二两三四五六七八九十]|\bhorizon\b|\bforecast\b",
            re.IGNORECASE,
        ),
    ),
    ("synthesize", re.compile(r"归纳|总结|综合|结论|\bsynthesize\b", re.IGNORECASE)),
    ("profile", re.compile(r"盘点|巡检|结构|字段|概览|体检|分群|\bprofile\b|\bschema\b", re.IGNORECASE)),
)
_FILTER_OP_MAP: Final[dict[str, AutonomousFilterOp]] = {
    "==": "eq",
    "=": "eq",
    "等于": "eq",
    "为": "eq",
    "是": "eq",
    "!=": "ne",
    "<>": "ne",
    "不等于": "ne",
    "非": "ne",
    "排除": "ne",
    ">=": "ge",
    "大于等于": "ge",
    "不少于": "ge",
    "不低于": "ge",
    "<=": "le",
    "小于等于": "le",
    "不超过": "le",
    "不高于": "le",
    ">": "gt",
    "大于": "gt",
    "高于": "gt",
    "超过": "gt",
    "<": "lt",
    "小于": "lt",
    "低于": "lt",
    "少于": "lt",
}
_CODE_TOKEN_RE: Final[re.Pattern[str]] = re.compile(r"(?<![A-Za-z0-9_])([DNFMV][1-9][0-9]?)(?![A-Za-z0-9_])")
_VALID_NODE_KINDS: Final[frozenset[str]] = frozenset(
    {
        "dataset",
        "excel",
        "trim",
        "convert_type",
        "missing_values",
        "validate_unique",
        "deduplicate",
        "clean",
        "standardize",
        "window_stats",
        "ml_cluster",
        "ml_supervised",
        "anomaly_detect",
        "ts_forecast",
        "association_rules",
        "subflow",
        "filter",
        "split",
        "join",
        "union",
        "lookup",
        "org_match",
        "aggregate",
        "post_calc",
        "select_rename",
        "sort",
        "output",
        "chart",
        "sql",
        "python",
        "formula",
    }
)
_VALID_MODEL_ACTIONS: Final[frozenset[str]] = frozenset(
    {
        "profile_schema",
        "add_filter",
        "add_deduplicate",
        "add_summary",
        "add_anomaly_check",
        "add_forecast",
        "synthesize_findings",
        "complete",
        "clarify",
    }
)


@dataclass(frozen=True, slots=True)
class _AutonomousCodebook:
    """服务端本地批准代号本（仅驻留服务端内存，绝不外发真实表头、列名、节点别名或筛选字面值）。"""

    dataset_code_by_source_node_id: dict[str, str]
    dataset_name_by_code: dict[str, str]
    node_id_to_code: dict[str, str]
    node_code_to_id: dict[str, str]
    col_name_to_code: dict[str, str]
    col_code_to_name: dict[str, str]
    value_code_to_literal: dict[str, str | int | float | bool]


def _is_key_column_name(col: str) -> bool:
    trimmed = col.strip()
    if not trimmed:
        return False
    if any(sub in trimmed for sub in _KEY_CN_SUBSTRINGS):
        return True
    camel_split = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", trimmed).lower()
    if camel_split in ("id", "uid", "uuid", "sn", "seq") or camel_split.endswith(_KEY_ASCII_SUFFIXES):
        return True
    parts = [p for p in re.split(r"[^a-z0-9]+", camel_split) if p]
    return len(parts) >= 2 and parts[-1] in _KEY_ASCII_TOKENS


def _column_role_for_source(col: str, *, is_measure: bool) -> AutonomousColumnRole:
    if is_measure:
        return "measure"
    if _is_time_column_name(col):
        return "time_dimension"
    if _is_key_column_name(col):
        return "key_dimension"
    return "dimension"


def _extract_local_filter_clause(
    text: str,
    *,
    known_columns: Sequence[str],
    measures: set[str],
) -> tuple[str, AutonomousFilterOp, str | int | float, tuple[int, int]] | None:
    """在服务端本地提取显式筛选条件（如 `region=华东` / `price > 20`），筛选字面值仅入本地代号本。"""
    if not text or not known_columns:
        return None
    op_pattern = "|".join(re.escape(op) for op in sorted(_FILTER_OP_MAP, key=len, reverse=True))
    for col in sorted(known_columns, key=len, reverse=True):
        is_ascii = bool(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", col))
        flags = re.IGNORECASE if is_ascii else 0
        prefix = r"(?<![A-Za-z0-9_])" if is_ascii else ""
        suffix = r"(?![A-Za-z0-9_])" if is_ascii else ""
        pat = re.compile(
            rf"{prefix}{re.escape(col)}{suffix}\s*({op_pattern})\s*"
            r"""(?:[「『"'`]([^「」『』"'`\r\n]+)[」』"'`]|([^\s，,。；;、)）"'`]+))""",
            flags,
        )
        m = pat.search(text)
        if m is None:
            continue
        raw_op = m.group(1)
        op = _FILTER_OP_MAP.get(raw_op)
        raw_val = (m.group(2) if m.group(2) is not None else (m.group(3) or "")).strip()
        if op is None or not raw_val:
            continue
        parsed_val: str | int | float = raw_val
        if op in ("gt", "ge", "lt", "le") or col in measures:
            try:
                num = float(raw_val)
                parsed_val = int(num) if num.is_integer() and "." not in raw_val else num
            except ValueError:
                if op in ("gt", "ge", "lt", "le"):
                    continue
        return col, op, parsed_val, m.span()
    return None


def _render_codes_for_display(text: str, codebook: _AutonomousCodebook) -> str:
    """仅在服务端本地将模型返回文案中的批准代号（D/N/F/M/V）还原为已授权列名或节点名用于前端展示（绝不回传模型）。"""
    if not text:
        return text

    def _replace(match: re.Match[str]) -> str:
        code = match.group(1)
        if code in codebook.col_code_to_name:
            return codebook.col_code_to_name[code]
        if code in codebook.value_code_to_literal:
            return str(codebook.value_code_to_literal[code])
        if code in codebook.node_code_to_id:
            return codebook.node_code_to_id[code]
        if code in codebook.dataset_name_by_code:
            return codebook.dataset_name_by_code[code]
        return code

    return _CODE_TOKEN_RE.sub(_replace, text)


def _next_approved_code(prefix: str, seq: int) -> str:
    if seq > 99:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "当前画布结构超过自主探索单次受控代号上限（最多 99 个节点/字段），请缩小画布范围后重试",
            detail={"reason": "autonomous_codebook_limit_exceeded", "prefix": prefix},
        )
    return f"{prefix}{seq}"


def _build_autonomous_decision_context(
    *,
    mode: p3.AutonomousTaskMode,
    goal: str,
    instruction: str | None,
    requested_action: p3.AutonomousActionKind | None,
    requested_source_node_id: str | None,
    requested_source_port: str | None,
    working_plan: dict[str, Any],
    canvas_ctx: _AutonomousCanvasContext,
    effective_ceiling: DatasetModelAccessLevel,
    used_steps: int,
    max_steps: int,
    completed_steps: Sequence[AnalysisAutonomousStep],
) -> tuple[AutonomousEncodedContext, _AutonomousCodebook]:
    """在服务端本地解析字段/目标/筛选语义并构造严格批准代号上下文（零真实列名、表头、别名、摘要或自由文本外发）。"""
    ceiling_str = effective_ceiling.value
    if ceiling_str not in ("schema", "summary", "sample", "detail"):
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "当前模型访问档位禁止外发，无法调用自主探索模型",
            detail={"reason": "model_access_denied", "ceiling_level": ceiling_str},
        )

    nodes: list[dict[str, Any]] = list(working_plan.get("nodes") or [])
    edges: list[dict[str, Any]] = list(working_plan.get("edges") or [])
    node_by_id = {str(n["id"]): n for n in nodes if isinstance(n, dict) and isinstance(n.get("id"), str)}
    source_by_id = {s.node_id: s for s in canvas_ctx.source_nodes}

    if requested_source_node_id is not None and requested_source_node_id not in node_by_id:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            f"指定的来源节点「{requested_source_node_id}」不存在于当前工作副本中",
            detail={
                "reason": "autonomous_source_not_found",
                "source_node_id": requested_source_node_id,
                "available_source_node_ids": _jlist([s.node_id for s in canvas_ctx.source_nodes]),
            },
        )
    if requested_source_port is not None and requested_source_port not in ("output", "matched", "unmatched"):
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            f"不支持的输出端口「{requested_source_port}」",
            detail={
                "reason": "autonomous_port_invalid",
                "source_port": requested_source_port,
                "allowed_ports": _jlist(["output", "matched", "unmatched"]),
            },
        )

    # 1. 为来源数据集、画布节点、来源字段与派生指标分配确定性批准代号（D/N/F/M）
    dataset_code_by_source_node_id: dict[str, str] = {}
    dataset_name_by_code: dict[str, str] = {}
    node_id_to_code: dict[str, str] = {}
    node_code_to_id: dict[str, str] = {}
    col_name_to_code: dict[str, str] = {}
    col_code_to_name: dict[str, str] = {}
    value_code_to_literal: dict[str, str | int | float | bool] = {}

    for idx, n in enumerate(nodes, 1):
        if not isinstance(n, dict) or not isinstance(n.get("id"), str):
            continue
        nid = str(n["id"])
        ncode = _next_approved_code("N", idx)
        node_id_to_code[nid] = ncode
        node_code_to_id[ncode] = nid

    field_seq = 0
    metric_seq = 0
    encoded_sources: list[AutonomousEncodedSource] = []
    all_source_dims: list[str] = []
    all_source_measures: list[str] = []
    for ds_idx, spec in enumerate(canvas_ctx.source_nodes, 1):
        dcode = _next_approved_code("D", ds_idx)
        dataset_code_by_source_node_id[spec.node_id] = dcode
        dataset_name_by_code[dcode] = spec.source_name
        root_code = node_id_to_code.get(spec.node_id)
        if root_code is None:
            continue
        col_roles: dict[str, AutonomousColumnRole] = {}
        for col in spec.dimensions:
            if col not in col_name_to_code:
                field_seq += 1
                fcode = _next_approved_code("F", field_seq)
                col_name_to_code[col] = fcode
                col_code_to_name[fcode] = col
            col_roles[col_name_to_code[col]] = _column_role_for_source(col, is_measure=False)
            if col not in all_source_dims:
                all_source_dims.append(col)
        for col in spec.measures:
            if col not in col_name_to_code:
                field_seq += 1
                fcode = _next_approved_code("F", field_seq)
                col_name_to_code[col] = fcode
                col_code_to_name[fcode] = col
            col_roles[col_name_to_code[col]] = _column_role_for_source(col, is_measure=True)
            if col not in all_source_measures:
                all_source_measures.append(col)
        encoded_sources.append(
            AutonomousEncodedSource(
                code=dcode,
                root=root_code,
                columns=col_roles,
                protected=spec.person_related,
            )
        )

    all_derived_measures: list[str] = []
    encoded_nodes: list[AutonomousEncodedNode] = []
    for n in nodes:
        if not isinstance(n, dict) or not isinstance(n.get("id"), str):
            continue
        nid = str(n["id"])
        ncode = node_id_to_code[nid]
        raw_kind = str(n.get("type") or "")
        if raw_kind not in _VALID_NODE_KINDS:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                f"工作副本包含不受支持的节点类型「{raw_kind}」，无法执行自主探索规划",
                detail={"reason": "autonomous_unsupported_node_kind", "node_type": raw_kind},
            )
        dims, measures, _ = _trace_node_schema(nid, node_by_id=node_by_id, edges=edges, source_by_id=source_by_id)
        enc_dims: list[str] = []
        for col in dims:
            if col not in col_name_to_code:
                field_seq += 1
                fcode = _next_approved_code("F", field_seq)
                col_name_to_code[col] = fcode
                col_code_to_name[fcode] = col
            enc_dims.append(col_name_to_code[col])
        enc_measures: list[str] = []
        for col in measures:
            if col not in col_name_to_code:
                metric_seq += 1
                mcode = _next_approved_code("M", metric_seq)
                col_name_to_code[col] = mcode
                col_code_to_name[mcode] = col
            enc_measures.append(col_name_to_code[col])
            if col not in all_source_measures and col not in all_derived_measures:
                all_derived_measures.append(col)
        encoded_nodes.append(
            AutonomousEncodedNode(
                code=ncode,
                kind=cast(NodeKind, raw_kind),
                dimensions=tuple(enc_dims),
                measures=tuple(enc_measures),
            )
        )

    encoded_edges: list[AutonomousEncodedEdge] = []
    for e in edges:
        if not isinstance(e, dict):
            continue
        src_id = str(e.get("source") or "")
        tgt_id = str(e.get("target") or "")
        if src_id not in node_id_to_code or tgt_id not in node_id_to_code:
            continue
        raw_port = str(e.get("source_port") or "output")
        safe_port: AutonomousPortName = raw_port if raw_port in ("output", "matched", "unmatched") else "output"
        encoded_edges.append(
            AutonomousEncodedEdge(
                source=node_id_to_code[src_id],
                source_port=safe_port,
                target=node_id_to_code[tgt_id],
            )
        )

    encoded_steps: list[AutonomousEncodedStep] = []
    for s in completed_steps:
        raw_act = str(s.action_kind)
        if raw_act not in _VALID_MODEL_ACTIONS:
            continue
        raw_added = (
            str(s.evidence_json.get("added_node_id"))
            if isinstance(s.evidence_json, dict) and isinstance(s.evidence_json.get("added_node_id"), str)
            else None
        )
        added_code = node_id_to_code.get(raw_added) if raw_added is not None else None
        encoded_steps.append(
            AutonomousEncodedStep(
                step_no=int(s.step_no),
                action_kind=cast(AutonomousModelAction, raw_act),
                added_node=added_code,
            )
        )

    # 2. 在服务端本地解析目标与步骤指令，转换为受控意图与代号提示；无法解析或缺失分母时本地澄清（零模型调用）
    all_known_cols = list(dict.fromkeys([*all_source_dims, *all_source_measures, *all_derived_measures]))
    measure_set = set(all_source_measures) | set(all_derived_measures)
    dim_set = set(all_source_dims)
    ignored_ids = {nid.lower() for nid in node_by_id} | {s.source_name.lower() for s in canvas_ctx.source_nodes}

    has_instruction = bool(instruction and instruction.strip())
    if requested_action is None:
        if has_instruction and instruction is not None and (clar := detect_question_clarification(instruction)):
            _raise_field_clarification(
                "；".join(clar.questions),
                available_dimensions=canvas_ctx.dimensions,
                available_measures=canvas_ctx.measures,
                source_node_id=requested_source_node_id or canvas_ctx.source_node_id,
                clarification_question="；".join(clar.questions),
            )
        if mode == "autonomous" and (clar := detect_question_clarification(goal)):
            _raise_field_clarification(
                "；".join(clar.questions),
                available_dimensions=canvas_ctx.dimensions,
                available_measures=canvas_ctx.measures,
                source_node_id=requested_source_node_id or canvas_ctx.source_node_id,
                clarification_question="；".join(clar.questions),
            )

    # 本地提取受控筛选语义（字面值仅写入本地 value_code_to_literal，外发仅带 V1）
    hinted_filter: AutonomousEncodedFilterHint | None = None
    scan_instruction = instruction or ""
    scan_goal = goal
    filter_clause = (
        _extract_local_filter_clause(scan_instruction, known_columns=all_known_cols, measures=measure_set)
        if has_instruction
        else None
    )
    if filter_clause is not None:
        flt_col, flt_op, flt_val, (start_idx, end_idx) = filter_clause
        scan_instruction = f"{scan_instruction[:start_idx]} {flt_col} {scan_instruction[end_idx:]}"
    else:
        filter_clause = _extract_local_filter_clause(scan_goal, known_columns=all_known_cols, measures=measure_set)
        if filter_clause is not None:
            flt_col, flt_op, flt_val, (start_idx, end_idx) = filter_clause
            scan_goal = f"{scan_goal[:start_idx]} {flt_col} {scan_goal[end_idx:]}"

    if filter_clause is not None:
        flt_col, flt_op, flt_val, _ = filter_clause
        flt_code = col_name_to_code.get(flt_col)
        if flt_code is not None and flt_code.startswith("F"):
            vcode = _next_approved_code("V", len(value_code_to_literal) + 1)
            value_code_to_literal[vcode] = flt_val
            hinted_filter = AutonomousEncodedFilterHint(field=flt_code, op=flt_op, value_code=vcode)

    mentioned_cols: list[str] = []
    if has_instruction:
        inst_mentioned, inst_unknown = _scan_text_for_fields(
            scan_instruction,
            known_columns=all_known_cols,
            ignored_identifiers=ignored_ids,
            strict_all_ascii=True,
        )
        if requested_action is None and inst_unknown:
            for term in inst_unknown:
                near = _find_near_synonym_candidates(term, all_known_cols)
                if len(near) >= 2:
                    raise AppError(
                        ErrorCode.VALIDATION_FAILED,
                        f"步骤指令中的「{term}」同时接近多个可见字段（{', '.join(near)}），请明确指定具体列名",
                        detail={
                            "reason": "autonomous_field_ambiguous",
                            "ambiguous_term": term,
                            "candidate_fields": _jlist(near),
                            "available_dimensions": _jlist(canvas_ctx.dimensions),
                            "available_measures": _jlist(canvas_ctx.measures),
                        },
                    )
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                f"步骤指令包含当前可见字段中不存在的列名：{', '.join(inst_unknown)}，已停止构造错误节点",
                detail={
                    "reason": "autonomous_field_not_found",
                    "unknown_fields": _jlist(inst_unknown),
                    "available_dimensions": _jlist(canvas_ctx.dimensions),
                    "available_measures": _jlist(canvas_ctx.measures),
                },
            )
        mentioned_cols.extend(inst_mentioned)

    goal_mentioned, goal_unknown = _scan_text_for_fields(
        scan_goal,
        known_columns=all_known_cols,
        ignored_identifiers=ignored_ids,
        strict_all_ascii=False,
    )
    if mode == "autonomous" and requested_action is None and goal_unknown:
        for term in goal_unknown:
            near = _find_near_synonym_candidates(term, all_known_cols)
            if len(near) >= 2:
                raise AppError(
                    ErrorCode.VALIDATION_FAILED,
                    f"探索目标中的「{term}」同时接近多个可见字段（{', '.join(near)}），请明确指定具体列名",
                    detail={
                        "reason": "autonomous_field_ambiguous",
                        "ambiguous_term": term,
                        "candidate_fields": _jlist(near),
                        "available_dimensions": _jlist(canvas_ctx.dimensions),
                        "available_measures": _jlist(canvas_ctx.measures),
                    },
                )
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            f"探索目标包含当前可见字段中不存在的列名：{', '.join(goal_unknown)}，请核对可见列名后重试",
            detail={
                "reason": "autonomous_field_not_found",
                "unknown_fields": _jlist(goal_unknown),
                "available_dimensions": _jlist(canvas_ctx.dimensions),
                "available_measures": _jlist(canvas_ctx.measures),
            },
        )
    for col in goal_mentioned:
        if col not in mentioned_cols:
            mentioned_cols.append(col)

    probe_text = f"{instruction or ''} {goal}".strip()
    intents: list[AutonomousGoalIntentCode] = []
    for intent_code, pat in _GOAL_INTENT_RULES:
        if (intent_code == "filter" and hinted_filter is not None) or pat.search(probe_text):
            intents.append(intent_code)

    hinted_dims: list[str] = []
    hinted_measures: list[str] = []
    hinted_dedup: list[str] = []
    hinted_time: list[str] = []
    explicit_time = _extract_explicit_time_column(instruction, all_known_cols) or _extract_explicit_time_column(
        goal, all_known_cols
    )
    if (
        explicit_time is not None
        and explicit_time in col_name_to_code
        and col_name_to_code[explicit_time].startswith("F")
    ):
        hinted_time.append(col_name_to_code[explicit_time])

    for col in mentioned_cols:
        code = col_name_to_code.get(col)
        if code is None:
            continue
        if col in dim_set and code.startswith("F"):
            if code not in hinted_dims:
                hinted_dims.append(code)
            if _is_key_column_name(col) and code not in hinted_dedup:
                hinted_dedup.append(code)
            if _is_time_column_name(col) and code not in hinted_time:
                hinted_time.append(code)
        elif col in measure_set and code not in hinted_measures:
            hinted_measures.append(code)

    raw_agg = _infer_agg_op_explicit(instruction) if has_instruction else None
    if raw_agg is None:
        raw_agg = _infer_agg_op_explicit(goal)
    hinted_agg_op: AutonomousAggOp | None
    if canvas_ctx.person_related and ("summary" in intents or raw_agg is not None):
        hinted_agg_op = "distinct_person"
    elif raw_agg in ("count", "sum", "avg"):
        hinted_agg_op = cast(AutonomousAggOp, raw_agg)
    else:
        hinted_agg_op = None

    raw_horizon = _extract_forecast_horizon(instruction) or _extract_forecast_horizon(goal)
    hinted_horizon: int | None = None
    if raw_horizon is not None:
        if mode == "autonomous" and requested_action is None and not (1 <= raw_horizon <= 36):
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                f"时间序列预测步长（{raw_horizon} 期）超出允许范围（1–36 期），请调整预测周期后重试",
                detail={"reason": "autonomous_forecast_horizon_out_of_range", "horizon": raw_horizon},
            )
        if 1 <= raw_horizon <= 36:
            hinted_horizon = raw_horizon

    if mode == "proactive_insight" and not intents:
        intents.append("profile")

    if (
        mode == "autonomous"
        and requested_action is None
        and not intents
        and not hinted_dims
        and not hinted_measures
        and hinted_filter is None
    ):
        hint = _format_available_columns_hint(canvas_ctx.dimensions, canvas_ctx.measures)
        _raise_field_clarification(
            f"当前探索目标或指令无法解析为受控分析意图或可见字段，请明确分析动作（如去重、筛选、汇总、异常排查、预测）及可见列名（{hint}）",
            available_dimensions=canvas_ctx.dimensions,
            available_measures=canvas_ctx.measures,
            source_node_id=requested_source_node_id or canvas_ctx.source_node_id,
            clarification_question=(
                f"请明确分析意图（去重、筛选、汇总、异常检测或预测）与可见字段（{hint}），系统不会将未解析自由文本外发给模型。"
            ),
        )

    valid_port: AutonomousPortName | None = (
        requested_source_port if requested_source_port in ("output", "matched", "unmatched") else None
    )
    requested_source_code = node_id_to_code[requested_source_node_id] if requested_source_node_id is not None else None

    encoded = AutonomousEncodedContext(
        mode=mode,
        requested_action=requested_action,
        requested_source_node=requested_source_code,
        requested_source_port=valid_port,
        ceiling=cast(Any, ceiling_str),
        protected=canvas_ctx.person_related,
        used_steps=used_steps,
        max_steps=max_steps,
        goal_intents=tuple(intents),
        hinted_dimensions=tuple(hinted_dims),
        hinted_measures=tuple(hinted_measures),
        hinted_dedup_fields=tuple(hinted_dedup),
        hinted_time_fields=tuple(hinted_time),
        hinted_agg_op=hinted_agg_op,
        hinted_filter=hinted_filter,
        hinted_forecast_horizon=hinted_horizon,
        sources=tuple(encoded_sources),
        nodes=tuple(encoded_nodes),
        edges=tuple(encoded_edges),
        completed_steps=tuple(encoded_steps),
    )
    codebook = _AutonomousCodebook(
        dataset_code_by_source_node_id=dataset_code_by_source_node_id,
        dataset_name_by_code=dataset_name_by_code,
        node_id_to_code=node_id_to_code,
        node_code_to_id=node_code_to_id,
        col_name_to_code=col_name_to_code,
        col_code_to_name=col_code_to_name,
        value_code_to_literal=value_code_to_literal,
    )
    return encoded, codebook


def _align_route_for_canvas(
    route: ResolvedSceneRoute,
    canvas_ctx: _AutonomousCanvasContext,
) -> ResolvedSceneRoute:
    """若主模型未获当前画布访问资格而备选模型已获批，则直接对齐已获批备选模型（仍须经过网关实时重验）。"""
    if (
        canvas_ctx.used_model_id is not None
        and route.primary.model_id != canvas_ctx.used_model_id
        and route.backup is not None
        and route.backup.model_id == canvas_ctx.used_model_id
    ):
        return replace(route, primary=route.backup, backup=None)
    return route


async def _invoke_autonomous_model_decision(
    *,
    ctx: TenantContext,
    account_id: UUID,
    employee_id: UUID,
    canvas_id: UUID,
    task_id: UUID | None,
    ai_run_id: UUID,
    route: ResolvedSceneRoute,
    decision_context: AutonomousEncodedContext,
    platform_session_factory: async_sessionmaker[AsyncSession],
    engine_pool: TenantEnginePool | None,
    clock: UtcClock,
    inner_model_builder: InnerModelBuilder | None,
) -> AutonomousDecisionResult:
    """在无数据库行锁状态下通过核准模型网关（GatewayModel）执行一次自主探索决策与主备四档实时重验。"""

    async def _recheck() -> None:
        async with (
            platform_session_factory() as ps,
            open_tenant_session(
                ctx.tenant_id,
                platform_session=ps,
                engine_pool=engine_pool,
                now=read_clock(clock),
            ) as ts,
        ):
            await ensure_tenant_config_loaded(ctx.tenant_id, tenant_session=ts, platform_session=ps)
            current = await refresh_tenant_grants(ctx, ts, platform_session=ps, now=read_clock(clock))
            await _load_autonomous_canvas_context(current, ts, ps, canvas_id)
            if task_id is not None:
                live_task = await ts.get(AnalysisAutonomousTask, task_id)
                if live_task is None or live_task.status != AnalysisAutonomousStatus.RUNNING.value:
                    raise AppError(
                        ErrorCode.OBJECT_VERSION_CONFLICT,
                        "自主探索任务状态已变更，已停止发送模型请求",
                        detail={"reason": "task_state_changed"},
                    )

    async def _authorize_target(
        model_id: UUID,
        model_name: str,
        provider_code: str,
        is_backup: bool,
    ) -> tuple[str, UUID]:
        async with (
            platform_session_factory() as ps,
            open_tenant_session(
                ctx.tenant_id,
                platform_session=ps,
                engine_pool=engine_pool,
                now=read_clock(clock),
            ) as ts,
        ):
            await ensure_tenant_config_loaded(ctx.tenant_id, tenant_session=ts, platform_session=ps)
            current = await refresh_tenant_grants(ctx, ts, platform_session=ps, now=read_clock(clock))
            live_canvas_ctx = await _load_autonomous_canvas_context(current, ts, ps, canvas_id)
            live_sources = live_canvas_ctx.source_access_inputs
        decision = ensure_model_target_authorized(
            model_id=model_id,
            model_name=model_name,
            provider_code=provider_code,
            is_backup=is_backup,
            tenant_id=ctx.tenant_id,
            sources=live_sources,
            purpose="structure_proposal",
            requested_level=DatasetModelAccessLevel.SCHEMA,
        )
        assert decision.used_model_id is not None
        return decision.effective_level.value, decision.used_model_id

    turn = AutonomousDecisionTurn(
        context=decision_context,
        check=_recheck,
        authorize_target=_authorize_target,
        retry_limit=2,
    )
    gateway_model = GatewayModel(
        route=route,
        platform_session_factory=platform_session_factory,
        tenant_id=ctx.tenant_id,
        account_id=account_id,
        employee_id=employee_id,
        run_id=ai_run_id,
        conversation_id=None,
        engine_pool=engine_pool,
        clock=lambda: read_clock(clock),
        inner_model_builder=inner_model_builder,
    )
    gateway_model.analysis = turn
    return await run_autonomous_decision(gateway_model, turn=turn)


def _resolve_model_upstream_node(
    *,
    requested_source_node_id: str | None,
    requested_source_port: str | None,
    referenced_fields: Sequence[str],
    nodes: list[dict[str, Any]],
    edges: list[dict[str, Any]],
    canvas_ctx: _AutonomousCanvasContext,
    prefer_latest_transform: bool,
    prefer_latest_aggregate: bool,
    goal: str,
    instruction: str | None,
) -> tuple[str, str, tuple[str, ...], tuple[str, ...], bool]:
    """根据模型给出的 source_node_id 或当前工作副本拓扑确定受权上游节点与可见列，禁止越权或跨来源盲猜。"""
    node_by_id = {str(n["id"]): n for n in nodes if isinstance(n, dict) and isinstance(n.get("id"), str)}
    source_by_id = {s.node_id: s for s in canvas_ctx.source_nodes}
    chosen_id = requested_source_node_id
    chosen_port = "output"

    if chosen_id is not None:
        if chosen_id not in node_by_id:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                f"模型指定的上游节点「{chosen_id}」不存在于当前工作副本中",
                detail={
                    "reason": "autonomous_source_not_found",
                    "source_node_id": chosen_id,
                    "available_source_node_ids": _jlist([s.node_id for s in canvas_ctx.source_nodes]),
                },
            )
    else:
        if prefer_latest_aggregate:
            latest_agg = _find_latest_node_of_types(nodes, {"aggregate"})
            if latest_agg is not None:
                agg_id = str(latest_agg["id"])
                agg_dims, agg_measures, _ = _trace_node_schema(
                    agg_id, node_by_id=node_by_id, edges=edges, source_by_id=source_by_id
                )
                agg_all = set(agg_dims) | set(agg_measures)
                if not referenced_fields or all(f in agg_all for f in referenced_fields):
                    chosen_id = agg_id
        if chosen_id is None and prefer_latest_transform and len(canvas_ctx.source_nodes) == 1:
            latest_transform = _find_latest_node_of_types(nodes, {"deduplicate", "filter"})
            if latest_transform is not None:
                chosen_id = str(latest_transform["id"])
        if chosen_id is None:
            if len(canvas_ctx.source_nodes) == 1:
                chosen_id = canvas_ctx.source_nodes[0].node_id
            elif len(canvas_ctx.source_nodes) > 1 and referenced_fields:
                matching = [
                    spec
                    for spec in canvas_ctx.source_nodes
                    if set(referenced_fields).issubset(set(spec.dimensions) | set(spec.measures))
                ]
                if len(matching) == 1:
                    chosen_id = matching[0].node_id
                elif len(matching) > 1:
                    raise AppError(
                        ErrorCode.VALIDATION_FAILED,
                        "画布包含多个拥有相同目标字段的来源节点，请通过 source_node_id 显式指定目标来源",
                        detail={
                            "reason": "autonomous_source_ambiguous",
                            "candidate_source_node_ids": _jlist([spec.node_id for spec in matching]),
                        },
                    )
            if chosen_id is None:
                if len(canvas_ctx.source_nodes) > 1:
                    raise AppError(
                        ErrorCode.VALIDATION_FAILED,
                        "当前画布包含多个数据来源，请明确指定目标来源节点",
                        detail={
                            "reason": "autonomous_source_ambiguous",
                            "candidate_source_node_ids": _jlist([spec.node_id for spec in canvas_ctx.source_nodes]),
                        },
                    )
                raise AppError(ErrorCode.VALIDATION_FAILED, "工作副本缺少可用数据来源节点，无法追加分析步骤")

    node_obj = node_by_id[chosen_id]
    if node_obj.get("type") == "split":
        chosen_port = _resolve_split_port(
            explicit_source_port=requested_source_port,
            instruction=instruction,
            goal=goal,
            split_node_id=chosen_id,
        )
    elif requested_source_port is not None and requested_source_port != "output":
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            f"节点「{chosen_id}」仅支持 output 输出端口，不支持「{requested_source_port}」",
            detail={
                "reason": "autonomous_port_invalid",
                "source_node_id": chosen_id,
                "source_port": requested_source_port,
                "allowed_ports": _jlist(["output"]),
            },
        )

    dims, measures, is_person = _trace_node_schema(
        chosen_id, node_by_id=node_by_id, edges=edges, source_by_id=source_by_id
    )
    return chosen_id, chosen_port, dims, measures, is_person or canvas_ctx.person_related


def _decode_model_node_code(
    raw_code: str | None,
    *,
    codebook: _AutonomousCodebook,
    canvas_ctx: _AutonomousCanvasContext,
) -> str | None:
    """将模型返回的节点批准代号（N1/N2...）严格解码为工作副本真实节点 ID，未知或未编码名称一律 Fail-Fast。"""
    if raw_code is None:
        return None
    cleaned = raw_code.strip()
    if not cleaned:
        return None
    node_id = codebook.node_code_to_id.get(cleaned)
    if node_id is None:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            f"模型指定的节点代号「{cleaned}」无效或不存在于当前工作副本中",
            detail={
                "reason": "autonomous_source_not_found",
                "source_node_code": cleaned,
                "available_source_node_ids": _jlist([s.node_id for s in canvas_ctx.source_nodes]),
            },
        )
    return node_id


def _decode_model_column_codes(
    raw_codes: Sequence[str],
    *,
    codebook: _AutonomousCodebook,
    allowed: Sequence[str],
    available_dimensions: Sequence[str],
    available_measures: Sequence[str],
    source_node_id: str,
) -> list[str]:
    """将模型返回的字段/指标批准代号（F1/M1...）严格解码为当前受权可见真实列名，任意未知代号或未编码名即 Fail-Fast。"""
    allowed_set = set(allowed)
    cleaned: list[str] = []
    unknown: list[str] = []
    for raw in raw_codes:
        code = raw.strip()
        if not code:
            continue
        real_name = codebook.col_code_to_name.get(code)
        if real_name is None or real_name not in allowed_set:
            if code not in unknown:
                unknown.append(code)
        elif real_name not in cleaned:
            cleaned.append(real_name)
    if unknown:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            f"模型决策包含无效或不在当前可见列中的字段代号：{', '.join(unknown)}，已按 Fail-Fast 拦截",
            detail={
                "reason": "autonomous_field_not_found",
                "source_node_id": source_node_id,
                "unknown_fields": _jlist(unknown),
                "available_dimensions": _jlist(available_dimensions),
                "available_measures": _jlist(available_measures),
            },
        )
    return cleaned


def _decode_model_column_codes_best_effort(
    raw_codes: Sequence[str],
    *,
    codebook: _AutonomousCodebook,
) -> list[str]:
    """仅用于上游来源节点消歧参考：把已登记代号解码为真实列名，未知代号保留原样交由后续严格校验拦截。"""
    return [codebook.col_code_to_name.get(c.strip(), c.strip()) for c in raw_codes if c.strip()]


def _convert_model_finding_drafts(
    decision: AutonomousStepDecision,
    *,
    codebook: _AutonomousCodebook,
    evidence_node_id: str | None,
) -> list[p3.AutonomousFindingItem]:
    return [
        p3.AutonomousFindingItem(
            category=draft.category,
            title=_render_codes_for_display(draft.title, codebook)[:120],
            detail=_render_codes_for_display(draft.detail, codebook)[:1000],
            evidence_node_id=evidence_node_id,
            confidence=draft.confidence,
            execution_verified=False,
        )
        for draft in decision.proposed_findings
    ]


def _apply_model_decision_to_plan(
    *,
    working_plan: dict[str, Any],
    decision: AutonomousStepDecision,
    decision_result: AutonomousDecisionResult,
    codebook: _AutonomousCodebook,
    ai_run_id: UUID,
    step_no: int,
    goal: str,
    instruction: str | None,
    requested_action: p3.AutonomousActionKind | None,
    explicit_source_node_id: str | None,
    explicit_source_port: str | None,
    canvas_ctx: _AutonomousCanvasContext,
    effective_ceiling: DatasetModelAccessLevel,
) -> tuple[
    p3.AutonomousActionKind,
    dict[str, Any],
    str,
    list[p3.AutonomousFindingItem],
    dict[str, Any],
    bool,
]:
    """严格解码并核验核准模型输出的批准代号决策（D/N/F/M/V），还原为受控工作副本节点，绝不放宽任何安全/字段红线。"""
    rendered_rationale = _render_codes_for_display(decision.rationale, codebook)

    if decision.action_kind == "clarify":
        hint = _format_available_columns_hint(canvas_ctx.dimensions, canvas_ctx.measures)
        rendered_question = (
            _render_codes_for_display(decision.clarification_question, codebook)
            if decision.clarification_question
            else None
        )
        clarify_msg = rendered_question or f"当前分析目标缺少明确口径，请补充说明（{hint}）"
        clarify_src = (
            explicit_source_node_id
            or (codebook.node_code_to_id.get(decision.source_node) if decision.source_node else None)
            or canvas_ctx.source_node_id
        )
        _raise_field_clarification(
            clarify_msg,
            available_dimensions=canvas_ctx.dimensions,
            available_measures=canvas_ctx.measures,
            source_node_id=clarify_src,
            clarification_question=rendered_question,
        )
        raise AssertionError("unreachable")

    resolved_action = decision.action_kind
    if requested_action is not None and resolved_action != requested_action:
        raise AppError(
            ErrorCode.AI_UNAVAILABLE,
            f"核准模型返回的动作（{resolved_action}）与显式请求动作（{requested_action}）不一致，已拦截",
            detail={
                "reason": "autonomous_action_mismatch",
                "requested_action": requested_action,
                "model_action": resolved_action,
            },
        )

    plan_after = copy.deepcopy(working_plan)
    nodes: list[dict[str, Any]] = list(plan_after.get("nodes") or [])
    edges: list[dict[str, Any]] = list(plan_after.get("edges") or [])
    plan_after["schema_version"] = 2
    plan_after["nodes"] = nodes
    plan_after["edges"] = edges
    positions = _ensure_positions(plan_after)
    existing_node_ids = {str(n["id"]) for n in nodes if isinstance(n, dict) and isinstance(n.get("id"), str)}
    existing_edge_ids = {str(e["id"]) for e in edges if isinstance(e, dict) and isinstance(e.get("id"), str)}

    decoded_model_src_id = _decode_model_node_code(decision.source_node, codebook=codebook, canvas_ctx=canvas_ctx)
    target_src_id = explicit_source_node_id or decoded_model_src_id
    target_src_port = explicit_source_port or decision.source_port
    ceiling_zh = model_access_label_zh(effective_ceiling)

    def _attach_model_evidence(
        ev: dict[str, Any],
        *,
        action: p3.AutonomousActionKind,
        step_findings: list[p3.AutonomousFindingItem],
    ) -> dict[str, Any]:
        effective_model_id = decision_result.model_id or canvas_ctx.used_model_id
        effective_model_name = decision_result.model_name or canvas_ctx.used_model_name
        ev.update(
            {
                "action_kind": action,
                "decision_source": "model",
                "model_id": str(effective_model_id) if effective_model_id is not None else None,
                "model_name": effective_model_name,
                "provider_code": decision_result.provider_code,
                "model_attempt": decision_result.attempt,
                "decision_rationale": rendered_rationale,
                "ai_run_id": str(ai_run_id),
                "gateway_input_tokens": decision_result.input_tokens,
                "gateway_output_tokens": decision_result.output_tokens,
                "gateway_cost_cny": _format_cost_cny(decision_result.cost_cny),
                "gateway_latency_ms": decision_result.latency_ms,
                "tokens_accounting_mode": "actual",
                "step_findings": [item.model_dump(mode="json") for item in step_findings],
            }
        )
        return ev

    # 1. 模型自主判断探索完成（不新增节点，任务转入 completed）
    if resolved_action == "complete":
        Plan.model_validate(plan_after)
        anchor_id = target_src_id or (str(nodes[-1]["id"]) if nodes and isinstance(nodes[-1], dict) else None)
        step_findings = _convert_model_finding_drafts(decision, codebook=codebook, evidence_node_id=anchor_id)
        if not any(f.category == "fact" for f in step_findings):
            step_findings.insert(
                0,
                p3.AutonomousFindingItem(
                    category="fact",
                    title="核准模型判定本轮探索分支构建完成",
                    detail=(
                        f"{rendered_rationale}（当前工作副本共 {len(nodes)} 个节点、{len(edges)} 条连线，"
                        f"正式画布仍保持第 {canvas_ctx.canvas.version} 版未改动。）"
                    )[:1000],
                    evidence_node_id=anchor_id,
                    confidence="high",
                    execution_verified=False,
                ),
            )
        summary = f"核准模型判定探索完成：{rendered_rationale}"[:500]
        evidence = _attach_model_evidence(
            {
                "added_node_id": None,
                "node_count_before": len(working_plan.get("nodes") or []),
                "node_count_after": len(nodes),
                "model_access_level_ceiling": effective_ceiling.value,
                "bound_source_node_id": anchor_id,
                "bound_source_port": target_src_port or "output",
                "bound_groups": [],
                "bound_measures": [],
                "bound_agg_op": None,
                "person_related": canvas_ctx.person_related,
                "nodes_executed": False,
                "execution_status": "plan_only_unexecuted",
                "tokens_accounting_mode": "actual",
            },
            action="complete",
            step_findings=step_findings,
        )
        return "complete", plan_after, summary, step_findings, evidence, True

    # 2. 新增筛选节点（add_filter）：禁止涉人明细筛选、严格解码字段代号 F 与筛选值代号 V（或数值阈值）
    if resolved_action == "add_filter":
        ref_flt = (
            _decode_model_column_codes_best_effort([decision.filter_column], codebook=codebook)
            if decision.filter_column
            else []
        )
        parent_id, parent_port, dims, measures, is_person = _resolve_model_upstream_node(
            requested_source_node_id=target_src_id,
            requested_source_port=target_src_port,
            referenced_fields=ref_flt,
            nodes=nodes,
            edges=edges,
            canvas_ctx=canvas_ctx,
            prefer_latest_transform=True,
            prefer_latest_aggregate=False,
            goal=goal,
            instruction=instruction,
        )
        if is_person:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "涉人来源禁止由自主探索追加行级筛选节点，请使用受保护汇总分支",
                detail={"reason": "person_detail_forbidden", "source_node_id": parent_id},
            )
        if not decision.filter_column or decision.filter_op is None:
            hint = _format_available_columns_hint(dims, measures)
            _raise_field_clarification(
                f"筛选步骤缺少明确的筛选列或比较方式，请补充后重试（{hint}）",
                available_dimensions=dims,
                available_measures=measures,
                source_node_id=parent_id,
            )
            raise AssertionError("unreachable")
        valid_cols = _decode_model_column_codes(
            [decision.filter_column],
            codebook=codebook,
            allowed=[*dims, *measures],
            available_dimensions=dims,
            available_measures=measures,
            source_node_id=parent_id,
        )
        col = valid_cols[0]
        filter_value: str | int | float | bool
        if decision.filter_value_code is not None:
            resolved_literal = codebook.value_code_to_literal.get(decision.filter_value_code)
            if resolved_literal is None:
                hint = _format_available_columns_hint(dims, measures)
                _raise_field_clarification(
                    f"筛选步骤引用的筛选值代号「{decision.filter_value_code}」无效，请明确具体筛选条件（{hint}）",
                    available_dimensions=dims,
                    available_measures=measures,
                    source_node_id=parent_id,
                )
                raise AssertionError("unreachable")
            filter_value = resolved_literal
        elif decision.filter_number_value is not None:
            if col not in measures:
                hint = _format_available_columns_hint(dims, measures)
                _raise_field_clarification(
                    f"非数值维度列「{col}」必须引用本地解析的筛选值代号，请明确筛选条件（{hint}）",
                    available_dimensions=dims,
                    available_measures=measures,
                    source_node_id=parent_id,
                )
                raise AssertionError("unreachable")
            filter_value = decision.filter_number_value
        else:
            hint = _format_available_columns_hint(dims, measures)
            _raise_field_clarification(
                f"筛选步骤缺少明确的筛选值，请在指令或目标中写明筛选条件（{hint}）",
                available_dimensions=dims,
                available_measures=measures,
                source_node_id=parent_id,
            )
            raise AssertionError("unreachable")

        added_node_id = _next_unique_key(existing_node_ids, "auto_flt", step_no)
        edge_id = _next_unique_key(existing_edge_ids, "auto_edge", step_no)
        flt_node: dict[str, Any] = {
            "id": added_node_id,
            "type": "filter",
            "label": f"自主筛选：{col}",
            "config_version": 1,
            "config": {
                "column": col,
                "op": decision.filter_op,
                "value": filter_value,
            },
        }
        FilterNode.model_validate(flt_node)
        nodes.append(flt_node)
        edges.append(
            {
                "id": edge_id,
                "source": parent_id,
                "source_port": parent_port,
                "target": added_node_id,
                "target_port": "main",
                "ordinal": 0,
            }
        )
        positions[added_node_id] = {"x": 80 + len(nodes) * 220, "y": 140}
        Plan.model_validate(plan_after)
        step_findings = [
            p3.AutonomousFindingItem(
                category="fact",
                title="工作副本已按模型决策配置条件筛选节点（尚未执行）",
                detail=(
                    f"基于上游节点 {parent_id} 新增筛选节点 {added_node_id}（{col} {decision.filter_op} "
                    f"{filter_value!r}）；决策理由：{rendered_rationale}"
                )[:1000],
                evidence_node_id=added_node_id,
                confidence="high",
                execution_verified=False,
            ),
            *_convert_model_finding_drafts(decision, codebook=codebook, evidence_node_id=added_node_id),
        ]
        summary = f"已在工作副本配置筛选节点 {added_node_id}（{col} {decision.filter_op} {filter_value!r}）"[:500]
        evidence = _attach_model_evidence(
            {
                "added_node_id": added_node_id,
                "node_count_before": len(working_plan.get("nodes") or []),
                "node_count_after": len(nodes),
                "model_access_level_ceiling": effective_ceiling.value,
                "bound_source_node_id": parent_id,
                "bound_source_port": parent_port,
                "bound_groups": [col] if col in dims else [],
                "bound_measures": [col] if col in measures else [],
                "bound_agg_op": None,
                "bound_filter": {"column": col, "op": decision.filter_op, "value": filter_value},
                "person_related": canvas_ctx.person_related,
                "nodes_executed": False,
                "execution_status": "plan_only_unexecuted",
                "tokens_accounting_mode": "actual",
            },
            action="add_filter",
            step_findings=step_findings,
        )
        return "add_filter", plan_after, summary, step_findings, evidence, False

    # 3. 新增去重节点（add_deduplicate）：禁止涉人明细操作、严格解码判重键与排序列代号
    if resolved_action == "add_deduplicate":
        all_req_codes = [*decision.dedup_keys, *([decision.dedup_order_by] if decision.dedup_order_by else [])]
        parent_id, parent_port, dims, measures, is_person = _resolve_model_upstream_node(
            requested_source_node_id=target_src_id,
            requested_source_port=target_src_port,
            referenced_fields=_decode_model_column_codes_best_effort(all_req_codes, codebook=codebook),
            nodes=nodes,
            edges=edges,
            canvas_ctx=canvas_ctx,
            prefer_latest_transform=True,
            prefer_latest_aggregate=False,
            goal=goal,
            instruction=instruction,
        )
        if is_person:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "涉人来源禁止由自主探索追加明细去重节点，请使用受保护汇总分支",
                detail={"reason": "person_detail_forbidden", "source_node_id": parent_id},
            )
        if not decision.dedup_keys:
            hint = _format_available_columns_hint(dims, measures)
            _raise_field_clarification(
                f"去重步骤必须明确指定判重键列（如采集编号），请补充后重试（{hint}）",
                available_dimensions=dims,
                available_measures=measures,
                source_node_id=parent_id,
            )
            raise AssertionError("unreachable")
        all_allowed = [*dims, *measures]
        valid_keys = _decode_model_column_codes(
            decision.dedup_keys,
            codebook=codebook,
            allowed=all_allowed,
            available_dimensions=dims,
            available_measures=measures,
            source_node_id=parent_id,
        )
        if decision.dedup_order_by is not None:
            valid_order = _decode_model_column_codes(
                [decision.dedup_order_by],
                codebook=codebook,
                allowed=all_allowed,
                available_dimensions=dims,
                available_measures=measures,
                source_node_id=parent_id,
            )[0]
        else:
            valid_order = valid_keys[0]
        added_node_id = _next_unique_key(existing_node_ids, "auto_dedup", step_no)
        edge_id = _next_unique_key(existing_edge_ids, "auto_edge", step_no)
        dedup_node: dict[str, Any] = {
            "id": added_node_id,
            "type": "deduplicate",
            "label": f"自主去重：{'、'.join(valid_keys)}",
            "config_version": 1,
            "config": {
                "keys": valid_keys,
                "order_by": valid_order,
                "descending": bool(decision.dedup_descending),
            },
        }
        DeduplicateNode.model_validate(dedup_node)
        nodes.append(dedup_node)
        edges.append(
            {
                "id": edge_id,
                "source": parent_id,
                "source_port": parent_port,
                "target": added_node_id,
                "target_port": "main",
                "ordinal": 0,
            }
        )
        positions[added_node_id] = {"x": 80 + len(nodes) * 220, "y": 140}
        Plan.model_validate(plan_after)
        step_findings = [
            p3.AutonomousFindingItem(
                category="fact",
                title="工作副本已按模型决策配置去重节点（尚未执行）",
                detail=(
                    f"基于上游节点 {parent_id} 新增去重节点 {added_node_id}（判重键：{'、'.join(valid_keys)}，"
                    f"排序列：{valid_order}）；决策理由：{rendered_rationale}"
                )[:1000],
                evidence_node_id=added_node_id,
                confidence="high",
                execution_verified=False,
            ),
            *_convert_model_finding_drafts(decision, codebook=codebook, evidence_node_id=added_node_id),
        ]
        summary = f"已在工作副本配置去重节点 {added_node_id}（判重键：{'、'.join(valid_keys)}）"[:500]
        evidence = _attach_model_evidence(
            {
                "added_node_id": added_node_id,
                "node_count_before": len(working_plan.get("nodes") or []),
                "node_count_after": len(nodes),
                "model_access_level_ceiling": effective_ceiling.value,
                "bound_source_node_id": parent_id,
                "bound_source_port": parent_port,
                "bound_groups": valid_keys,
                "bound_measures": [],
                "bound_agg_op": None,
                "bound_dedup_keys": valid_keys,
                "bound_dedup_order_by": valid_order,
                "person_related": canvas_ctx.person_related,
                "nodes_executed": False,
                "execution_status": "plan_only_unexecuted",
                "tokens_accounting_mode": "actual",
            },
            action="add_deduplicate",
            step_findings=step_findings,
        )
        return "add_deduplicate", plan_after, summary, step_findings, evidence, False

    # 4. 其余动作（profile_schema / add_summary / add_anomaly_check / add_forecast / synthesize_findings）：
    #    - 自动决策模式（requested_action is None）：严格解码模型批准代号并构造受控节点，
    #      校验全部解码列名属于当前可见受权列、阻断涉人越权与幻觉代号，绝不猜首维；
    #    - 显式动作模式（requested_action is not None）：复用经严格预检的用户指令字段绑定并附加模型决策理由与发现。
    if resolved_action == "add_forecast" and canvas_ctx.person_related:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "涉人数据（含已保护涉人汇总）禁止执行时间序列预测，请使用非涉人业务数据源",
            detail={
                "reason": "person_forecast_forbidden",
                "source_node_id": target_src_id or canvas_ctx.source_node_id,
            },
        )

    if resolved_action == "add_summary" and requested_action is None:
        all_ref = _decode_model_column_codes_best_effort(
            [*decision.group_by, *decision.measure_columns], codebook=codebook
        )
        parent_id, parent_port, dims, measures, is_person = _resolve_model_upstream_node(
            requested_source_node_id=target_src_id,
            requested_source_port=target_src_port,
            referenced_fields=all_ref,
            nodes=nodes,
            edges=edges,
            canvas_ctx=canvas_ctx,
            prefer_latest_transform=True,
            prefer_latest_aggregate=False,
            goal=goal,
            instruction=instruction,
        )
        valid_groups = _decode_model_column_codes(
            decision.group_by,
            codebook=codebook,
            allowed=dims,
            available_dimensions=dims,
            available_measures=measures,
            source_node_id=parent_id,
        )
        valid_measures = _decode_model_column_codes(
            decision.measure_columns,
            codebook=codebook,
            allowed=measures,
            available_dimensions=dims,
            available_measures=measures,
            source_node_id=parent_id,
        )
        if not valid_groups and not valid_measures:
            hint = _format_available_columns_hint(dims, measures)
            _raise_field_clarification(
                f"模型汇总决策未绑定明确维度或度量列，禁止猜测首个字段（{hint}）",
                available_dimensions=dims,
                available_measures=measures,
                source_node_id=parent_id,
            )
            raise AssertionError("unreachable")

        agg_op = decision.agg_op or ("distinct_person" if is_person else ("sum" if valid_measures else "count"))
        if not is_person and not valid_measures and agg_op in ("sum", "avg"):
            hint = _format_available_columns_hint(dims, measures)
            _raise_field_clarification(
                f"模型汇总决策指定了数值聚合（{agg_op}）但缺少度量列，请明确度量列（{hint}）",
                available_dimensions=dims,
                available_measures=measures,
                source_node_id=parent_id,
            )
            raise AssertionError("unreachable")

        added_node_id = _next_unique_key(existing_node_ids, "auto_agg", step_no)
        edge_id = _next_unique_key(existing_edge_ids, "auto_edge", step_no)
        if is_person:
            agg_measures = [{"op": "distinct_person", "column": None, "alias": "person_count"}]
            measure_desc = "去重人数（person_count）"
            effective_op = "distinct_person"
        elif valid_measures and agg_op in ("sum", "avg"):
            agg_measures = [{"op": agg_op, "column": m, "alias": f"{m}_{agg_op}"} for m in valid_measures]
            measure_desc = "、".join(f"{m}({agg_op})" for m in valid_measures)
            effective_op = agg_op
        else:
            agg_measures = [{"op": "count", "column": None, "alias": "row_count"}]
            measure_desc = "记录计数（row_count）"
            effective_op = "count"

        nodes.append(
            {
                "id": added_node_id,
                "type": "aggregate",
                "label": "自主汇总分析",
                "config_version": 1,
                "config": {"groups": valid_groups, "measures": agg_measures, "display": "table"},
            }
        )
        edges.append(
            {
                "id": edge_id,
                "source": parent_id,
                "source_port": parent_port,
                "target": added_node_id,
                "target_port": "main",
                "ordinal": 0,
            }
        )
        positions[added_node_id] = {"x": 80 + len(nodes) * 220, "y": 140}
        Plan.model_validate(plan_after)
        group_desc = f"按「{'、'.join(valid_groups)}」分组" if valid_groups else "全局汇总"
        summary = f"已在工作副本配置汇总节点 {added_node_id}（尚未执行，{group_desc}，度量：{measure_desc}）"[:500]
        step_findings = [
            p3.AutonomousFindingItem(
                category="fact",
                title="工作副本已按模型决策配置分组汇总节点（尚未执行）",
                detail=(
                    f"基于上游节点 {parent_id} 新增汇总节点 {added_node_id}（{group_desc}，度量：{measure_desc}）；"
                    f"决策理由：{rendered_rationale}"
                )[:1000],
                evidence_node_id=added_node_id,
                confidence="high",
                execution_verified=False,
            ),
            *_convert_model_finding_drafts(decision, codebook=codebook, evidence_node_id=added_node_id),
        ]
        if not any(f.category == "hypothesis" for f in step_findings):
            step_findings.append(
                p3.AutonomousFindingItem(
                    category="hypothesis",
                    title="待验证的业务分组差异假设",
                    detail=(
                        f"初步假设：{group_desc}后的核心指标在不同分组间存在结构差异；"
                        "当前节点尚未执行，须运行节点并复核汇总事实后确认。"
                    ),
                    evidence_node_id=added_node_id,
                    confidence="low",
                    execution_verified=False,
                )
            )
        evidence = _attach_model_evidence(
            {
                "added_node_id": added_node_id,
                "node_count_before": len(working_plan.get("nodes") or []),
                "node_count_after": len(nodes),
                "model_access_level_ceiling": effective_ceiling.value,
                "bound_source_node_id": parent_id,
                "bound_source_port": parent_port,
                "bound_groups": valid_groups,
                "bound_measures": valid_measures,
                "bound_agg_op": effective_op,
                "person_related": canvas_ctx.person_related,
                "nodes_executed": False,
                "execution_status": "plan_only_unexecuted",
                "tokens_accounting_mode": "actual",
            },
            action="add_summary",
            step_findings=step_findings,
        )
        return "add_summary", plan_after, summary, step_findings, evidence, False

    if resolved_action == "add_anomaly_check" and requested_action is None:
        parent_id, parent_port, dims, measures, is_person = _resolve_model_upstream_node(
            requested_source_node_id=target_src_id,
            requested_source_port=target_src_port,
            referenced_fields=_decode_model_column_codes_best_effort(decision.measure_columns, codebook=codebook),
            nodes=nodes,
            edges=edges,
            canvas_ctx=canvas_ctx,
            prefer_latest_transform=True,
            prefer_latest_aggregate=True,
            goal=goal,
            instruction=instruction,
        )
        valid_measures = _decode_model_column_codes(
            decision.measure_columns,
            codebook=codebook,
            allowed=measures,
            available_dimensions=dims,
            available_measures=measures,
            source_node_id=parent_id,
        )
        if not valid_measures:
            parent_type = next((n.get("type") for n in nodes if n.get("id") == parent_id), None)
            if len(measures) == 1 and parent_type == "aggregate":
                valid_measures = [measures[0]]
            else:
                hint = _format_available_columns_hint(dims, measures)
                _raise_field_clarification(
                    f"模型异常检测决策必须绑定明确的数值指标列（{hint}）",
                    available_dimensions=dims,
                    available_measures=measures,
                    source_node_id=parent_id,
                )
                raise AssertionError("unreachable")
        if is_person and next((n.get("type") for n in nodes if n.get("id") == parent_id), None) != "aggregate":
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                f"涉人来源禁止直接对未汇总明细字段「{valid_measures[0]}」执行窗口监测，请先追加受保护汇总步骤",
                detail={"reason": "person_detail_forbidden", "requested_field": valid_measures[0]},
            )
        target_measure = valid_measures[0]
        added_node_id = _next_unique_key(existing_node_ids, "auto_anom", step_no)
        edge_id = _next_unique_key(existing_edge_ids, "auto_edge", step_no)
        nodes.append(
            {
                "id": added_node_id,
                "type": "window_stats",
                "label": "自主异常分位监测",
                "config_version": 1,
                "config": {
                    "metric": "percent_rank",
                    "value_column": target_measure,
                    "descending": True,
                    "output_column": f"{target_measure}_pct_rank",
                },
            }
        )
        edges.append(
            {
                "id": edge_id,
                "source": parent_id,
                "source_port": parent_port,
                "target": added_node_id,
                "target_port": "main",
                "ordinal": 0,
            }
        )
        positions[added_node_id] = {"x": 80 + len(nodes) * 220, "y": 220}
        Plan.model_validate(plan_after)
        summary = f"已在工作副本配置异常监测节点 {added_node_id}（尚未执行，目标列：{target_measure}）"[:500]
        step_findings = [
            p3.AutonomousFindingItem(
                category="fact",
                title="工作副本已按模型决策配置异常分位监测节点（尚未执行）",
                detail=(
                    f"基于上游节点 {parent_id} 的数值列「{target_measure}」配置异常监测节点 {added_node_id}；"
                    f"决策理由：{rendered_rationale}"
                )[:1000],
                evidence_node_id=added_node_id,
                confidence="high",
                execution_verified=False,
            ),
            *_convert_model_finding_drafts(decision, codebook=codebook, evidence_node_id=added_node_id),
        ]
        if not any(f.category == "hypothesis" for f in step_findings):
            step_findings.append(
                p3.AutonomousFindingItem(
                    category="hypothesis",
                    title="异常峰值可能由结构性波动或口径变更导致",
                    detail="待核实假设：运行节点后检出的高位离群点须人工核对来源与口径。",
                    evidence_node_id=added_node_id,
                    confidence="low",
                    execution_verified=False,
                )
            )
        evidence = _attach_model_evidence(
            {
                "added_node_id": added_node_id,
                "node_count_before": len(working_plan.get("nodes") or []),
                "node_count_after": len(nodes),
                "model_access_level_ceiling": effective_ceiling.value,
                "bound_source_node_id": parent_id,
                "bound_source_port": parent_port,
                "bound_groups": [],
                "bound_measures": [target_measure],
                "bound_agg_op": None,
                "person_related": canvas_ctx.person_related,
                "nodes_executed": False,
                "execution_status": "plan_only_unexecuted",
                "tokens_accounting_mode": "actual",
            },
            action="add_anomaly_check",
            step_findings=step_findings,
        )
        return "add_anomaly_check", plan_after, summary, step_findings, evidence, False

    if resolved_action == "add_forecast" and requested_action is None:
        ref_cols = _decode_model_column_codes_best_effort(
            [
                *decision.group_by,
                *decision.measure_columns,
                *([decision.time_column] if decision.time_column else []),
            ],
            codebook=codebook,
        )
        parent_id, parent_port, dims, measures, is_person = _resolve_model_upstream_node(
            requested_source_node_id=target_src_id,
            requested_source_port=target_src_port,
            referenced_fields=ref_cols,
            nodes=nodes,
            edges=edges,
            canvas_ctx=canvas_ctx,
            prefer_latest_transform=True,
            prefer_latest_aggregate=True,
            goal=goal,
            instruction=instruction,
        )
        if is_person:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "涉人数据（含已保护涉人汇总）禁止执行时间序列预测，请使用非涉人业务数据源",
                detail={"reason": "person_forecast_forbidden", "source_node_id": parent_id},
            )
        valid_measures = _decode_model_column_codes(
            decision.measure_columns,
            codebook=codebook,
            allowed=measures,
            available_dimensions=dims,
            available_measures=measures,
            source_node_id=parent_id,
        )
        if not valid_measures:
            hint = _format_available_columns_hint(dims, measures)
            _raise_field_clarification(
                f"模型预测决策必须绑定明确的数值指标列（{hint}）",
                available_dimensions=dims,
                available_measures=measures,
                source_node_id=parent_id,
            )
            raise AssertionError("unreachable")
        if not decision.time_column:
            hint = _format_available_columns_hint(dims, measures)
            _raise_field_clarification(
                f"模型预测决策必须明确指定时间周期列（{hint}）",
                available_dimensions=dims,
                available_measures=measures,
                source_node_id=parent_id,
            )
            raise AssertionError("unreachable")
        time_col = _decode_model_column_codes(
            [decision.time_column],
            codebook=codebook,
            allowed=[*dims, *measures],
            available_dimensions=dims,
            available_measures=measures,
            source_node_id=parent_id,
        )[0]
        target_measure = valid_measures[0]
        if time_col == target_measure:
            _raise_field_clarification(
                f"时间周期列「{time_col}」不能与预测指标列相同，请分别指定",
                available_dimensions=dims,
                available_measures=measures,
                source_node_id=parent_id,
            )
            raise AssertionError("unreachable")
        group_by = [
            g
            for g in _decode_model_column_codes(
                decision.group_by,
                codebook=codebook,
                allowed=dims,
                available_dimensions=dims,
                available_measures=measures,
                source_node_id=parent_id,
            )
            if g != time_col
        ]
        if len(group_by) > 6:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                f"时间序列预测最多支持 6 个分组维度，当前指定了 {len(group_by)} 个",
                detail={"reason": "autonomous_forecast_too_many_groups", "group_by": _jlist(group_by)},
            )
        horizon = decision.forecast_horizon
        if horizon is None:
            hint = _format_available_columns_hint(dims, measures)
            _raise_field_clarification(
                f"时间序列预测必须明确预测步长（1–36 期，{hint}）",
                available_dimensions=dims,
                available_measures=measures,
                source_node_id=parent_id,
            )
            raise AssertionError("unreachable")
        forecast_method = decision.forecast_method or "holt_linear"
        added_node_id = _next_unique_key(existing_node_ids, "auto_fcst", step_no)
        edge_id = _next_unique_key(existing_edge_ids, "auto_edge", step_no)
        fc_cfg: dict[str, Any] = {
            "time_column": time_col,
            "value_column": target_measure,
            "group_by": group_by,
            "method": forecast_method,
            "horizon": horizon,
            "confidence_level": 0.95,
        }
        if forecast_method == "holt_linear":
            fc_cfg["alpha"] = 0.4
            fc_cfg["beta"] = 0.2
        else:
            fc_cfg["window"] = 3
        fc_node = {
            "id": added_node_id,
            "type": "ts_forecast",
            "label": "自主时间序列预测",
            "config_version": 1,
            "config": fc_cfg,
        }
        TsForecastNode.model_validate(fc_node)
        nodes.append(fc_node)
        edges.append(
            {
                "id": edge_id,
                "source": parent_id,
                "source_port": parent_port,
                "target": added_node_id,
                "target_port": "main",
                "ordinal": 0,
            }
        )
        positions[added_node_id] = {"x": 80 + len(nodes) * 220, "y": 300}
        Plan.model_validate(plan_after)
        summary = (
            f"已在工作副本配置时间序列预测节点 {added_node_id}（尚未执行，时间列：{time_col}，"
            f"指标：{target_measure}，未来 {horizon} 期）"
        )[:500]
        step_findings = [
            p3.AutonomousFindingItem(
                category="fact",
                title="工作副本已按模型决策配置时间序列预测节点（尚未执行）",
                detail=(
                    f"基于上游节点 {parent_id} 配置预测节点 {added_node_id}（时间列：{time_col}，"
                    f"指标：{target_measure}，未来 {horizon} 期）；决策理由：{rendered_rationale}"
                )[:1000],
                evidence_node_id=added_node_id,
                confidence="high",
                execution_verified=False,
            ),
            *_convert_model_finding_drafts(decision, codebook=codebook, evidence_node_id=added_node_id),
        ]
        if not any(f.category == "limitation" for f in step_findings):
            step_findings.append(
                p3.AutonomousFindingItem(
                    category="limitation",
                    title="时间序列预测适用边界与待执行说明",
                    detail="当前仅配置预测节点尚未实际运行，执行后若独立回测点不足将置空置信区间而绝不伪造区间。",
                    evidence_node_id=added_node_id,
                    confidence="high",
                    execution_verified=False,
                )
            )
        evidence = _attach_model_evidence(
            {
                "added_node_id": added_node_id,
                "node_count_before": len(working_plan.get("nodes") or []),
                "node_count_after": len(nodes),
                "model_access_level_ceiling": effective_ceiling.value,
                "bound_source_node_id": parent_id,
                "bound_source_port": parent_port,
                "bound_groups": group_by,
                "bound_measures": [target_measure],
                "bound_agg_op": None,
                "bound_time_column": time_col,
                "bound_forecast_group_by": group_by,
                "bound_forecast_horizon": horizon,
                "bound_forecast_method": forecast_method,
                "person_related": canvas_ctx.person_related,
                "nodes_executed": False,
                "execution_status": "plan_only_unexecuted",
                "tokens_accounting_mode": "actual",
            },
            action="add_forecast",
            step_findings=step_findings,
        )
        return "add_forecast", plan_after, summary, step_findings, evidence, False

    # 5. profile_schema / synthesize_findings 或显式动作复用严格预绑定的指令参数
    plan_after, summary, base_findings, base_evidence = _apply_exploration_step(
        working_plan=working_plan,
        action_kind=resolved_action,
        step_no=step_no,
        goal=goal,
        instruction=instruction,
        canvas_ctx=canvas_ctx,
        effective_ceiling=effective_ceiling,
        explicit_source_node_id=explicit_source_node_id or decoded_model_src_id,
        explicit_source_port=explicit_source_port or decision.source_port,
    )
    anchor_id = (
        str(base_evidence.get("added_node_id"))
        if isinstance(base_evidence.get("added_node_id"), str)
        else (
            str(base_evidence.get("bound_source_node_id"))
            if isinstance(base_evidence.get("bound_source_node_id"), str)
            else canvas_ctx.source_node_id
        )
    )
    model_findings = _convert_model_finding_drafts(decision, codebook=codebook, evidence_node_id=anchor_id)
    merged_findings = [*base_findings, *model_findings]
    if not any(f.category == "limitation" for f in merged_findings) and resolved_action == "profile_schema":
        merged_findings.append(
            p3.AutonomousFindingItem(
                category="limitation",
                title="未执行实时计算前的口径边界",
                detail=f"当前步骤仅基于受权元数据完成模型决策（访问上限：{ceiling_zh}），尚未执行真实计算。",
                evidence_node_id=anchor_id,
                confidence="medium",
                execution_verified=False,
            )
        )
    evidence = _attach_model_evidence(base_evidence, action=resolved_action, step_findings=merged_findings)
    return resolved_action, plan_after, summary, merged_findings, evidence, False


def _rebuild_findings_from_steps(steps: Sequence[AnalysisAutonomousStep]) -> list[dict[str, Any]]:
    rebuilt: list[dict[str, Any]] = []
    for step in sorted(steps, key=lambda item: (item.step_no, str(item.id))):
        if step.status != AnalysisAutonomousStepStatus.COMPLETED.value:
            continue
        raw_findings = step.evidence_json.get("step_findings") if isinstance(step.evidence_json, dict) else None
        if isinstance(raw_findings, list):
            for entry in raw_findings:
                validated = p3.AutonomousFindingItem.model_validate(entry)
                rebuilt.append(validated.model_dump(mode="json"))
    return rebuilt


# 不注册为 AI 工具：启动自主探索涉及预算上限校验、工作副本初始化与租户开关门禁，须由用户显式发起。
async def start_autonomous_task(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    payload: p3.StartAutonomousTaskRequest,
    clock: UtcClock = utc_now,
) -> p3.AutonomousTaskItem:
    """发起有界预算 AI 自主探索或主动洞察任务（仅深拷贝正式画布至独立工作副本，绝不修改正式画布）。"""
    ctx = (
        await enter_tenant_write_guard(
            ctx,
            platform,
            db,
            required_permission=AI_ASSISTANT_USE,
            clock=clock,
        )
    ).ctx
    account_id, employee_id = _require_autonomous_employee(ctx)
    limits = _read_autonomous_limits(ctx.tenant_id)

    if payload.mode == AnalysisAutonomousMode.PROACTIVE_INSIGHT.value and limits.proactive_insights_disabled:
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            _PROACTIVE_DISABLED_MESSAGE,
            detail={"reason": "proactive_insights_disabled"},
        )

    if payload.max_steps is not None and payload.max_steps > limits.max_steps_limit:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            f"请求的步数上限（{payload.max_steps}）超过当前租户允许的最大步数（{limits.max_steps_limit}）",
            detail={
                "reason": "max_steps_exceeds_tenant_limit",
                "requested": payload.max_steps,
                "limit": limits.max_steps_limit,
            },
        )
    if payload.token_budget is not None and payload.token_budget > limits.token_budget_limit:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            f"请求的令牌预算（{payload.token_budget}）超过当前租户允许的最大令牌预算（{limits.token_budget_limit}）",
            detail={
                "reason": "token_budget_exceeds_tenant_limit",
                "requested": payload.token_budget,
                "limit": limits.token_budget_limit,
            },
        )

    canvas_ctx = await _load_autonomous_canvas_context(ctx, db, platform, payload.canvas_id)
    _assert_model_ceiling_allows_exploration(
        canvas_ctx.model_access_level_ceiling,
        denied_reason=canvas_ctx.model_denied_reason,
        denied_message=canvas_ctx.model_denied_message,
    )

    effective_max_steps = payload.max_steps if payload.max_steps is not None else limits.max_steps_limit
    effective_token_budget = payload.token_budget if payload.token_budget is not None else limits.token_budget_limit
    now = read_clock(clock)

    task = AnalysisAutonomousTask(
        id=uuid4(),
        canvas_id=canvas_ctx.canvas.id,
        project_id=canvas_ctx.canvas.project_id,
        goal=payload.goal,
        mode=payload.mode,
        status=AnalysisAutonomousStatus.RUNNING.value,
        max_steps=effective_max_steps,
        used_steps=0,
        token_budget=effective_token_budget,
        used_tokens=0,
        estimated_cost_micro_usd=0,
        model_access_level_ceiling=canvas_ctx.model_access_level_ceiling.value,
        working_plan_json=copy.deepcopy(canvas_ctx.canvas.definition),
        base_canvas_version=int(canvas_ctx.canvas.version),
        findings_json=[],
        applied_to_draft=False,
        owner_account_id=account_id,
        owner_employee_id=employee_id,
        version=1,
        created_at=now,
        updated_at=now,
        finished_at=None,
    )
    db.add(task)
    await db.flush()

    await _audit_autonomous_task(
        db,
        account_id=account_id,
        employee_id=employee_id,
        task=task,
        operation="start",
    )
    item = _serialize_task(task, steps=())
    await db.commit()
    return item


# 不注册为 AI 工具：单步推进受服务端预算硬拦截、四档权限重验、核准模型网关决策与工作副本快照约束。
async def step_autonomous_task(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    task_id: UUID,
    payload: p3.StepAutonomousTaskRequest | None = None,
    clock: UtcClock = utc_now,
    *,
    platform_session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    secret_box: SecretBox,
    engine_pool: TenantEnginePool | None = None,
    inner_model_builder: InnerModelBuilder | None = None,
) -> p3.AutonomousTaskItem:
    """经核准模型网关推进一步自主探索（无跨 I/O 行锁）：执行前硬拦截步数/预算与显式绑定，仅修改工作副本并留存快照。"""
    # --- Phase 1：短事务预检权限、状态、预算与显式指令绑定，并解析主备模型路由 ---
    ctx = (
        await enter_tenant_write_guard(
            ctx,
            platform,
            db,
            required_permission=AI_ASSISTANT_USE,
            clock=clock,
        )
    ).ctx
    account_id, employee_id = _require_autonomous_employee(ctx)
    req = payload if payload is not None else p3.StepAutonomousTaskRequest()
    limits = _read_autonomous_limits(ctx.tenant_id)
    task, canvas_ctx = await _load_owned_task_for_update(
        ctx,
        db,
        platform,
        task_id=task_id,
        account_id=account_id,
        employee_id=employee_id,
    )

    if task.mode == AnalysisAutonomousMode.PROACTIVE_INSIGHT.value and limits.proactive_insights_disabled:
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            _PROACTIVE_DISABLED_MESSAGE,
            detail={"reason": "proactive_insights_disabled"},
        )

    if task.status == AnalysisAutonomousStatus.PAUSED.value:
        raise AppError(
            ErrorCode.OBJECT_VERSION_CONFLICT,
            "任务已暂停，请先恢复后再继续推进步骤",
            detail={"reason": "task_paused", "status": task.status},
        )
    if task.status == AnalysisAutonomousStatus.BUDGET_EXHAUSTED.value:
        raise AppError(
            ErrorCode.ANALYSIS_LIMIT,
            "任务步数或令牌预算已耗尽，无法继续执行",
            detail={"reason": "budget_exhausted", "status": task.status},
        )
    if task.status != AnalysisAutonomousStatus.RUNNING.value:
        raise AppError(
            ErrorCode.OBJECT_VERSION_CONFLICT,
            "任务已结束，无法继续推进步骤",
            detail={"reason": "task_already_finished", "status": task.status},
        )

    effective_ceiling = min_model_access_level(
        parse_model_access_level(task.model_access_level_ceiling),
        canvas_ctx.model_access_level_ceiling,
    )
    _assert_model_ceiling_allows_exploration(
        effective_ceiling,
        denied_reason=canvas_ctx.model_denied_reason,
        denied_message=canvas_ctx.model_denied_message,
    )

    existing_steps = await _load_task_steps(db, task.id)
    completed_steps = [s for s in existing_steps if s.status == AnalysisAutonomousStepStatus.COMPLETED.value]
    next_step_no = (max((int(s.step_no) for s in existing_steps), default=0)) + 1

    effective_max_steps = min(int(task.max_steps), limits.max_steps_limit)
    effective_token_budget = min(int(task.token_budget), limits.token_budget_limit)
    preflight_tokens = _min_step_preflight_tokens()
    now = read_clock(clock)

    if (
        int(task.used_steps) >= effective_max_steps
        or int(task.used_tokens) >= effective_token_budget
        or int(task.used_tokens) + preflight_tokens > effective_token_budget
    ):
        task.status = AnalysisAutonomousStatus.BUDGET_EXHAUSTED.value
        task.finished_at = now
        task.updated_at = now
        task.version = int(task.version) + 1
        await db.flush()
        await _audit_autonomous_task(
            db,
            account_id=account_id,
            employee_id=employee_id,
            task=task,
            operation="budget_exhausted",
            outcome=TenantAuditOutcome.DENIED,
        )
        await db.commit()
        raise AppError(
            ErrorCode.ANALYSIS_LIMIT,
            "自主探索任务已达步数或令牌预算上限，已自动停止新增执行",
            detail={
                "reason": "budget_exhausted",
                "used_steps": int(task.used_steps),
                "max_steps": effective_max_steps,
                "used_tokens": int(task.used_tokens),
                "min_preflight_tokens": preflight_tokens,
                "token_budget": effective_token_budget,
            },
        )

    plan_snapshot = copy.deepcopy(task.working_plan_json)
    # 若调用方显式指定经典动作，先在调用模型前执行严格字段/来源/涉人预校验，避免对非法指令发出无效模型请求。
    if req.action_kind in ("profile_schema", "add_summary", "add_anomaly_check", "add_forecast", "synthesize_findings"):
        _apply_exploration_step(
            working_plan=copy.deepcopy(plan_snapshot),
            action_kind=req.action_kind,
            step_no=next_step_no,
            goal=task.goal,
            instruction=req.instruction,
            canvas_ctx=canvas_ctx,
            effective_ceiling=effective_ceiling,
            explicit_source_node_id=req.source_node_id,
            explicit_source_port=req.source_port,
        )
    elif req.action_kind in ("add_filter", "add_deduplicate") and canvas_ctx.person_related:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "涉人来源禁止由自主探索追加行级筛选或明细去重节点，请使用受保护汇总分支",
            detail={
                "reason": "person_detail_forbidden",
                "source_node_id": req.source_node_id or canvas_ctx.source_node_id,
            },
        )

    raw_route = await resolve_scene_route(
        platform,
        db,
        tenant_id=ctx.tenant_id,
        scene=AiScene.ANALYSIS_CHAT,
        app_env=settings.app_env,
        secret_box=secret_box,
        allow_backup_only=True,
    )
    route = _align_route_for_canvas(raw_route, canvas_ctx)
    validate_autonomous_prompt_version(route.prompt_version)

    decision_context, codebook = _build_autonomous_decision_context(
        mode=cast(p3.AutonomousTaskMode, task.mode),
        goal=task.goal,
        instruction=req.instruction,
        requested_action=req.action_kind,
        requested_source_node_id=req.source_node_id,
        requested_source_port=req.source_port,
        working_plan=plan_snapshot,
        canvas_ctx=canvas_ctx,
        effective_ceiling=effective_ceiling,
        used_steps=int(task.used_steps),
        max_steps=effective_max_steps,
        completed_steps=completed_steps,
    )
    expected_task_version = int(task.version)
    task_canvas_id = task.canvas_id
    # 立即释放事务与行锁，严禁跨模型网络调用持有数据库连接。
    await db.rollback()
    await platform.rollback()

    # --- Phase 2：无数据库行锁状态下调用核准模型网关并执行实时主备四档校验 ---
    ai_run_id = uuid4()
    decision_result = await _invoke_autonomous_model_decision(
        ctx=ctx,
        account_id=account_id,
        employee_id=employee_id,
        canvas_id=task_canvas_id,
        task_id=task_id,
        ai_run_id=ai_run_id,
        route=route,
        decision_context=decision_context,
        platform_session_factory=platform_session_factory,
        engine_pool=engine_pool,
        clock=clock,
        inner_model_builder=inner_model_builder,
    )

    # --- Phase 3：重新进入短事务行锁核验版本/实时权限/预算，安全落盘模型决策 ---
    ctx = (
        await enter_tenant_write_guard(
            ctx,
            platform,
            db,
            required_permission=AI_ASSISTANT_USE,
            clock=clock,
        )
    ).ctx
    limits = _read_autonomous_limits(ctx.tenant_id)
    task_live = await db.scalar(
        sa.select(AnalysisAutonomousTask)
        .where(AnalysisAutonomousTask.id == task_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if task_live is None:
        raise AppError(ErrorCode.NOT_FOUND, _TASK_NOT_FOUND_MESSAGE)
    canvas_ctx_live = await _load_autonomous_canvas_context(ctx, db, platform, task_live.canvas_id)
    if task_live.owner_employee_id != employee_id or task_live.owner_account_id != account_id:
        raise AppError(ErrorCode.PERMISSION_DENIED, _OWNER_ONLY_MESSAGE)
    if task_live.mode == AnalysisAutonomousMode.PROACTIVE_INSIGHT.value and limits.proactive_insights_disabled:
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            _PROACTIVE_DISABLED_MESSAGE,
            detail={"reason": "proactive_insights_disabled"},
        )
    if task_live.status != AnalysisAutonomousStatus.RUNNING.value or int(task_live.version) != expected_task_version:
        raise AppError(
            ErrorCode.OBJECT_VERSION_CONFLICT,
            "自主探索任务在模型决策期间已被并发修改、暂停或终止，已放弃本次写入",
            detail={
                "reason": "task_state_changed",
                "expected_version": expected_task_version,
                "current_version": int(task_live.version),
                "status": task_live.status,
            },
        )

    effective_ceiling_live = min_model_access_level(
        parse_model_access_level(task_live.model_access_level_ceiling),
        canvas_ctx_live.model_access_level_ceiling,
    )
    _assert_model_ceiling_allows_exploration(
        effective_ceiling_live,
        denied_reason=canvas_ctx_live.model_denied_reason,
        denied_message=canvas_ctx_live.model_denied_message,
    )

    existing_steps_live = await _load_task_steps(db, task_live.id)
    next_step_no_live = (max((int(s.step_no) for s in existing_steps_live), default=0)) + 1
    plan_before = copy.deepcopy(task_live.working_plan_json)

    resolved_action, plan_after, summary, step_findings, evidence, mark_completed = _apply_model_decision_to_plan(
        working_plan=plan_before,
        decision=decision_result.decision,
        decision_result=decision_result,
        codebook=codebook,
        ai_run_id=ai_run_id,
        step_no=next_step_no_live,
        goal=task_live.goal,
        instruction=req.instruction,
        requested_action=req.action_kind,
        explicit_source_node_id=req.source_node_id,
        explicit_source_port=req.source_port,
        canvas_ctx=canvas_ctx_live,
        effective_ceiling=effective_ceiling_live,
    )

    actual_tokens = max(0, int(decision_result.input_tokens)) + max(0, int(decision_result.output_tokens))
    effective_max_steps_live = min(int(task_live.max_steps), limits.max_steps_limit)
    effective_token_budget_live = min(int(task_live.token_budget), limits.token_budget_limit)
    now_commit = read_clock(clock)

    # 先按网关实测消耗落盘本步记账，再根据累计真实 Token/步数是否触顶决定是否立即锁入 budget_exhausted，
    # 防止单步真实消耗超剩余预算时丢账或允许继续超额推进。
    step = AnalysisAutonomousStep(
        id=uuid4(),
        task_id=task_live.id,
        step_no=next_step_no_live,
        action_kind=resolved_action,
        status=AnalysisAutonomousStepStatus.COMPLETED.value,
        summary=summary,
        plan_before_json=plan_before,
        plan_after_json=plan_after,
        evidence_json=evidence,
        tokens_used=actual_tokens,
        created_at=now_commit,
    )
    db.add(step)

    all_steps = [*existing_steps_live, step]
    task_live.working_plan_json = plan_after
    task_live.model_access_level_ceiling = effective_ceiling_live.value
    task_live.used_steps = int(task_live.used_steps) + 1
    task_live.used_tokens = int(task_live.used_tokens) + actual_tokens
    task_live.findings_json = [
        *(task_live.findings_json or []),
        *(item.model_dump(mode="json") for item in step_findings),
    ]
    task_live.applied_to_draft = False

    token_exhausted = int(task_live.used_tokens) >= effective_token_budget_live
    step_exhausted = (not mark_completed) and int(task_live.used_steps) >= effective_max_steps_live
    if token_exhausted or step_exhausted:
        task_live.status = AnalysisAutonomousStatus.BUDGET_EXHAUSTED.value
        task_live.finished_at = now_commit
    elif mark_completed:
        task_live.status = AnalysisAutonomousStatus.COMPLETED.value
        task_live.finished_at = now_commit
    task_live.version = int(task_live.version) + 1
    task_live.updated_at = now_commit
    await db.flush()

    await _audit_autonomous_task(
        db,
        account_id=account_id,
        employee_id=employee_id,
        task=task_live,
        operation="step",
    )
    if token_exhausted or step_exhausted:
        await _audit_autonomous_task(
            db,
            account_id=account_id,
            employee_id=employee_id,
            task=task_live,
            operation="budget_exhausted",
            outcome=TenantAuditOutcome.DENIED,
        )
    item = _serialize_task(task_live, steps=all_steps)
    await db.commit()
    return item


# 不注册为 AI 工具：暂停/恢复/停止属于人类用户的显式任务控制权，禁止模型自行篡改。
async def pause_autonomous_task(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    task_id: UUID,
    clock: UtcClock = utc_now,
) -> p3.AutonomousTaskItem:
    """暂停运行中的自主探索任务（仅任务发起人可操作，非项目成员返回 404）。"""
    ctx = (
        await enter_tenant_write_guard(
            ctx,
            platform,
            db,
            required_permission=AI_ASSISTANT_USE,
            clock=clock,
        )
    ).ctx
    account_id, employee_id = _require_autonomous_employee(ctx)
    task, _canvas_ctx = await _load_owned_task_for_update(
        ctx,
        db,
        platform,
        task_id=task_id,
        account_id=account_id,
        employee_id=employee_id,
    )
    if task.status != AnalysisAutonomousStatus.RUNNING.value:
        raise AppError(
            ErrorCode.OBJECT_VERSION_CONFLICT,
            "仅运行中的自主探索任务可暂停",
            detail={"reason": "invalid_task_state", "status": task.status},
        )

    now = read_clock(clock)
    task.status = AnalysisAutonomousStatus.PAUSED.value
    task.version = int(task.version) + 1
    task.updated_at = now
    await db.flush()

    await _audit_autonomous_task(
        db,
        account_id=account_id,
        employee_id=employee_id,
        task=task,
        operation="pause",
    )
    steps = await _load_task_steps(db, task.id)
    item = _serialize_task(task, steps=steps)
    await db.commit()
    return item


# 不注册为 AI 工具：任务恢复须由任务发起人显式触发并重检预算与授权。
async def resume_autonomous_task(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    task_id: UUID,
    clock: UtcClock = utc_now,
) -> p3.AutonomousTaskItem:
    """恢复已暂停的自主探索任务（仅任务发起人可操作，非项目成员返回 404）。"""
    ctx = (
        await enter_tenant_write_guard(
            ctx,
            platform,
            db,
            required_permission=AI_ASSISTANT_USE,
            clock=clock,
        )
    ).ctx
    account_id, employee_id = _require_autonomous_employee(ctx)
    limits = _read_autonomous_limits(ctx.tenant_id)
    task, canvas_ctx = await _load_owned_task_for_update(
        ctx,
        db,
        platform,
        task_id=task_id,
        account_id=account_id,
        employee_id=employee_id,
    )
    if task.status != AnalysisAutonomousStatus.PAUSED.value:
        raise AppError(
            ErrorCode.OBJECT_VERSION_CONFLICT,
            "仅已暂停的自主探索任务可恢复",
            detail={"reason": "invalid_task_state", "status": task.status},
        )

    if task.mode == AnalysisAutonomousMode.PROACTIVE_INSIGHT.value and limits.proactive_insights_disabled:
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            _PROACTIVE_DISABLED_MESSAGE,
            detail={"reason": "proactive_insights_disabled"},
        )

    effective_ceiling = min_model_access_level(
        parse_model_access_level(task.model_access_level_ceiling),
        canvas_ctx.model_access_level_ceiling,
    )
    _assert_model_ceiling_allows_exploration(
        effective_ceiling,
        denied_reason=canvas_ctx.model_denied_reason,
        denied_message=canvas_ctx.model_denied_message,
    )

    effective_max_steps = min(int(task.max_steps), limits.max_steps_limit)
    effective_token_budget = min(int(task.token_budget), limits.token_budget_limit)
    now = read_clock(clock)
    if int(task.used_steps) >= effective_max_steps or int(task.used_tokens) >= effective_token_budget:
        task.status = AnalysisAutonomousStatus.BUDGET_EXHAUSTED.value
        task.finished_at = now
        task.version = int(task.version) + 1
        task.updated_at = now
        await db.flush()
        await _audit_autonomous_task(
            db,
            account_id=account_id,
            employee_id=employee_id,
            task=task,
            operation="budget_exhausted",
            outcome=TenantAuditOutcome.DENIED,
        )
        await db.commit()
        raise AppError(
            ErrorCode.ANALYSIS_LIMIT,
            "任务步数或令牌预算已耗尽，无法恢复执行",
            detail={"reason": "budget_exhausted"},
        )

    task.status = AnalysisAutonomousStatus.RUNNING.value
    task.version = int(task.version) + 1
    task.updated_at = now
    await db.flush()

    await _audit_autonomous_task(
        db,
        account_id=account_id,
        employee_id=employee_id,
        task=task,
        operation="resume",
    )
    steps = await _load_task_steps(db, task.id)
    item = _serialize_task(task, steps=steps)
    await db.commit()
    return item


# 不注册为 AI 工具：任务终止属于人类控制权。
async def stop_autonomous_task(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    task_id: UUID,
    clock: UtcClock = utc_now,
) -> p3.AutonomousTaskItem:
    """终止运行中或已暂停的自主探索任务（保留已完成步骤与工作副本供核查或撤销）。"""
    ctx = (
        await enter_tenant_write_guard(
            ctx,
            platform,
            db,
            required_permission=AI_ASSISTANT_USE,
            clock=clock,
        )
    ).ctx
    account_id, employee_id = _require_autonomous_employee(ctx)
    task, _canvas_ctx = await _load_owned_task_for_update(
        ctx,
        db,
        platform,
        task_id=task_id,
        account_id=account_id,
        employee_id=employee_id,
    )
    if task.status not in (
        AnalysisAutonomousStatus.RUNNING.value,
        AnalysisAutonomousStatus.PAUSED.value,
    ):
        raise AppError(
            ErrorCode.OBJECT_VERSION_CONFLICT,
            "任务已处于结束状态，无需重复停止",
            detail={"reason": "task_already_finished", "status": task.status},
        )

    now = read_clock(clock)
    task.status = AnalysisAutonomousStatus.STOPPED.value
    task.finished_at = now
    task.version = int(task.version) + 1
    task.updated_at = now
    await db.flush()

    await _audit_autonomous_task(
        db,
        account_id=account_id,
        employee_id=employee_id,
        task=task,
        operation="stop",
    )
    steps = await _load_task_steps(db, task.id)
    item = _serialize_task(task, steps=steps)
    await db.commit()
    return item


# 不注册为 AI 工具：工作副本逐步回退由任务发起人显式执行。
async def undo_last_step(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    task_id: UUID,
    clock: UtcClock = utc_now,
) -> p3.AutonomousTaskItem:
    """确定性撤销最近一个已完成步骤：将 working_plan_json 恢复为该步的 plan_before_json 并同步更新 findings_json。

    已消耗的 used_steps、used_tokens 与估算成本绝不退还，防止通过反复撤销绕过租户预算上限。
    """
    ctx = (
        await enter_tenant_write_guard(
            ctx,
            platform,
            db,
            required_permission=AI_ASSISTANT_USE,
            clock=clock,
        )
    ).ctx
    account_id, employee_id = _require_autonomous_employee(ctx)
    task, _canvas_ctx = await _load_owned_task_for_update(
        ctx,
        db,
        platform,
        task_id=task_id,
        account_id=account_id,
        employee_id=employee_id,
    )

    steps = await _load_task_steps(db, task.id)
    last_completed = next(
        (step for step in reversed(steps) if step.status == AnalysisAutonomousStepStatus.COMPLETED.value),
        None,
    )
    if last_completed is None:
        raise AppError(
            ErrorCode.OBJECT_VERSION_CONFLICT,
            "当前没有可撤销的已完成探索步骤",
            detail={"reason": "no_completed_step_to_undo"},
        )

    now = read_clock(clock)
    last_completed.status = AnalysisAutonomousStepStatus.UNDONE.value
    task.working_plan_json = copy.deepcopy(last_completed.plan_before_json)
    task.findings_json = _rebuild_findings_from_steps(steps)
    task.applied_to_draft = False
    task.version = int(task.version) + 1
    task.updated_at = now
    await db.flush()

    await _audit_autonomous_task(
        db,
        account_id=account_id,
        employee_id=employee_id,
        task=task,
        operation="undo",
    )
    item = _serialize_task(task, steps=steps)
    await db.commit()
    return item


# 不注册为 AI 工具：将探索工作副本写入个人草稿涉及画布编辑授权，须由用户显式确认触发。
async def apply_task_to_draft(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    task_id: UUID,
    clock: UtcClock = utc_now,
    *,
    payload: p3.ApplyAutonomousDraftRequest | None = None,
) -> p3.ApplyAutonomousDraftResponse:
    """仅将任务的 working_plan_json 写入调用者个人草稿 AnalysisDraft，绝不修改正式画布 AnalysisCanvas.definition。

    并发与过期防误覆写门禁（Blocker 4）：
    - 正式画布已升级（canvas.version != task.base_canvas_version）-> 409 autonomous_canvas_version_stale；
    - 调用方传入 expected_canvas_version 且不匹配 -> 409 canvas_version_conflict；
    - 已存在个人草稿时须传入匹配的 expected_draft_revision 或显式 force_overwrite_draft=True，
      否则返回 409 existing_draft_confirmation_required / draft_revision_conflict 并保持原草稿零改动。
    """
    ctx = (
        await enter_tenant_write_guard(
            ctx,
            platform,
            db,
            required_permission=ANALYSIS_CANVAS_MANAGE,
            clock=clock,
        )
    ).ctx
    require_permission(ctx, AI_ASSISTANT_USE)
    account_id, employee_id = _require_autonomous_employee(ctx)
    task, canvas_ctx = await _load_owned_task_for_update(
        ctx,
        db,
        platform,
        task_id=task_id,
        account_id=account_id,
        employee_id=employee_id,
    )
    if canvas_ctx.project_archived:
        raise AppError(ErrorCode.PERMISSION_DENIED, "已归档项目不可将自主探索结果写入个人草稿")
    if not canvas_ctx.can_edit_canvas:
        raise AppError(ErrorCode.PERMISSION_DENIED, "无权编辑该画布，无法将探索工作副本写入个人草稿")

    req = payload if payload is not None else p3.ApplyAutonomousDraftRequest()
    # 行锁正式画布并重载最新版本号，消除并发保存画布与写入个人草稿之间的 TOCTOU 窗口。
    locked_canvas = await db.scalar(
        sa.select(AnalysisCanvas)
        .where(AnalysisCanvas.id == canvas_ctx.canvas.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if locked_canvas is None:
        raise AppError(ErrorCode.NOT_FOUND, _CANVAS_UNAVAILABLE_MESSAGE)
    live_canvas_version = int(locked_canvas.version)
    task_base_version = int(task.base_canvas_version)
    if live_canvas_version != task_base_version:
        raise AppError(
            ErrorCode.OBJECT_VERSION_CONFLICT,
            (
                f"正式画布已更新至第 {live_canvas_version} 版"
                f"（本探索任务基于第 {task_base_version} 版创建），"
                "已阻止过期工作副本覆盖草稿，请基于最新画布重新探索"
            ),
            detail={
                "reason": "autonomous_canvas_version_stale",
                "base_canvas_version": task_base_version,
                "current_canvas_version": live_canvas_version,
            },
        )
    if req.expected_canvas_version is not None and int(req.expected_canvas_version) != live_canvas_version:
        raise AppError(
            ErrorCode.OBJECT_VERSION_CONFLICT,
            f"期望画布版本（{req.expected_canvas_version}）与当前正式画布版本（{live_canvas_version}）不一致",
            detail={
                "reason": "canvas_version_conflict",
                "expected_canvas_version": int(req.expected_canvas_version),
                "current_canvas_version": live_canvas_version,
            },
        )

    # 校验工作副本为合法画布草稿定义并核对全部依赖数据集实时权限与版本。
    draft_plan = dto.DraftPlan.model_validate(task.working_plan_json)
    ds_ids = {
        UUID(str(node.config["dataset_id"]))
        for node in draft_plan.nodes
        if node.type == "dataset" and node.config.get("dataset_id") not in (None, "")
    }
    if ds_ids and await authorized_dependencies(ctx, db, ds_ids, project_id=canvas_ctx.canvas.project_id) is None:
        raise AppError(ErrorCode.PERMISSION_DENIED, "工作副本依赖的数据集授权已失效，无法写入个人草稿")
    ds_vers = await dataset_versions(db, ds_ids)
    if ds_vers.keys() != ds_ids:
        raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "工作副本依赖的数据集已不存在，无法写入个人草稿")

    existing_draft = await db.scalar(
        sa.select(AnalysisDraft).where(*draft_owner(ctx, canvas_ctx.canvas.id)).with_for_update()
    )
    if existing_draft is not None:
        if req.expected_draft_revision is not None:
            if existing_draft.revision != req.expected_draft_revision:
                raise AppError(
                    ErrorCode.OBJECT_VERSION_CONFLICT,
                    "个人草稿已在其他操作中更新，请刷新最新草稿版本后再确认覆写",
                    detail={
                        "reason": "draft_revision_conflict",
                        "expected_draft_revision": str(req.expected_draft_revision),
                        "current_draft_revision": str(existing_draft.revision),
                        "current_canvas_version": live_canvas_version,
                    },
                )
        elif not req.force_overwrite_draft:
            raise AppError(
                ErrorCode.OBJECT_VERSION_CONFLICT,
                "检测到您在该画布已有未保存的个人草稿，请先确认覆写（提供当前草稿版本或显式确认）后再写入",
                detail={
                    "reason": "existing_draft_confirmation_required",
                    "current_draft_revision": str(existing_draft.revision),
                    "current_canvas_version": live_canvas_version,
                },
            )
    elif req.expected_draft_revision is not None:
        raise AppError(
            ErrorCode.OBJECT_VERSION_CONFLICT,
            "期望覆写的个人草稿已不存在，请刷新状态后重试",
            detail={
                "reason": "draft_revision_conflict",
                "expected_draft_revision": str(req.expected_draft_revision),
                "current_draft_revision": None,
                "current_canvas_version": live_canvas_version,
            },
        )

    parameters = [Parameter.model_validate(p) for p in (locked_canvas.parameters or [])]
    draft_content = dto.DraftContent(
        canvas_id=canvas_ctx.canvas.id,
        version=live_canvas_version,
        project_id=canvas_ctx.canvas.project_id,
        dataset_versions=ds_vers,
        definition=draft_plan,
        parameters=parameters,
    )
    content_json = draft_content.model_dump(mode="json")

    revision = uuid4()
    if existing_draft is not None:
        existing_draft.content = content_json
        existing_draft.revision = revision
    else:
        db.add(
            AnalysisDraft(
                revision=revision,
                account_id=account_id,
                employee_id=employee_id,
                canvas_id=canvas_ctx.canvas.id,
                content=content_json,
            )
        )

    now = read_clock(clock)
    task.applied_to_draft = True
    task.version = int(task.version) + 1
    task.updated_at = now
    try:
        await db.flush()
    except IntegrityError as exc:
        raise AppError(
            ErrorCode.OBJECT_VERSION_CONFLICT,
            "个人草稿已在其他窗口并发写入，请刷新最新草稿状态后再确认覆写",
            detail={
                "reason": "draft_revision_conflict",
                "current_canvas_version": live_canvas_version,
            },
        ) from exc

    await _audit_autonomous_task(
        db,
        account_id=account_id,
        employee_id=employee_id,
        task=task,
        operation="apply_to_draft",
    )
    steps = await _load_task_steps(db, task.id)
    task_item = _serialize_task(task, steps=steps)
    await db.commit()
    return p3.ApplyAutonomousDraftResponse(
        task_id=task.id,
        canvas_id=canvas_ctx.canvas.id,
        draft_revision=revision,
        applied_to_draft=True,
        working_plan_json=copy.deepcopy(task.working_plan_json),
        task=task_item,
    )


# 不注册为 AI 工具：查询任务详情受画布实时权限与所有者边界保护。
async def get_autonomous_task(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    task_id: UUID,
) -> p3.AutonomousTaskItem:
    """读取单个自主探索任务详情及步骤轨迹（非项目成员 404，非所有者 403）。"""
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)
    account_id, employee_id = _require_autonomous_employee(ctx)
    require_permission(ctx, ANALYSIS_CANVAS_READ)

    task = await db.get(AnalysisAutonomousTask, task_id)
    if task is None:
        raise AppError(ErrorCode.NOT_FOUND, _TASK_NOT_FOUND_MESSAGE)
    await _load_autonomous_canvas_context(ctx, db, platform, task.canvas_id)
    if task.owner_employee_id != employee_id or task.owner_account_id != account_id:
        raise AppError(ErrorCode.PERMISSION_DENIED, _OWNER_ONLY_MESSAGE)

    steps = await _load_task_steps(db, task.id)
    return _serialize_task(task, steps=steps)


# 不注册为 AI 工具：任务列表仅向本人返回当前仍具读权画布下的自主探索任务。
async def list_autonomous_tasks(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    canvas_id: UUID | None = None,
    project_id: UUID | None = None,
    mode: p3.AutonomousTaskMode | None = None,
    limit: int = 50,
) -> p3.AutonomousTaskListResponse:
    """列出当前调用者发起的自主探索与主动洞察任务。"""
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)
    account_id, employee_id = _require_autonomous_employee(ctx)
    require_permission(ctx, ANALYSIS_CANVAS_READ)

    if canvas_id is not None:
        canvas_ctx = await _load_autonomous_canvas_context(ctx, db, platform, canvas_id)
        if project_id is not None and canvas_ctx.canvas.project_id != project_id:
            raise AppError(ErrorCode.NOT_FOUND, _CANVAS_UNAVAILABLE_MESSAGE)
    elif project_id is not None:
        proj = await evaluate_project_access(db, ctx=ctx, project_id=project_id)
        if not proj.can_read:
            raise AppError(ErrorCode.NOT_FOUND, "分析项目不存在")

    clauses = [
        AnalysisAutonomousTask.owner_account_id == account_id,
        AnalysisAutonomousTask.owner_employee_id == employee_id,
    ]
    if canvas_id is not None:
        clauses.append(AnalysisAutonomousTask.canvas_id == canvas_id)
    if project_id is not None:
        clauses.append(AnalysisAutonomousTask.project_id == project_id)
    if mode is not None:
        clauses.append(AnalysisAutonomousTask.mode == mode)

    safe_limit = max(1, min(int(limit), 100))
    rows = list(
        (
            await db.scalars(
                sa.select(AnalysisAutonomousTask)
                .where(*clauses)
                .order_by(AnalysisAutonomousTask.created_at.desc(), AnalysisAutonomousTask.id.desc())
                .limit(safe_limit)
            )
        ).all()
    )

    visible_rows: list[AnalysisAutonomousTask] = []
    checked_canvases: dict[UUID, bool] = {}
    for row in rows:
        allowed = checked_canvases.get(row.canvas_id)
        if allowed is None:
            try:
                await _load_autonomous_canvas_context(ctx, db, platform, row.canvas_id)
                allowed = True
            except AppError:
                allowed = False
            checked_canvases[row.canvas_id] = allowed
        if allowed:
            visible_rows.append(row)

    step_map: dict[UUID, list[AnalysisAutonomousStep]] = {row.id: [] for row in visible_rows}
    if visible_rows:
        all_steps = (
            await db.scalars(
                sa.select(AnalysisAutonomousStep)
                .where(AnalysisAutonomousStep.task_id.in_([row.id for row in visible_rows]))
                .order_by(AnalysisAutonomousStep.step_no.asc(), AnalysisAutonomousStep.id.asc())
            )
        ).all()
        for st in all_steps:
            step_map[st.task_id].append(st)

    items = [_serialize_task(row, steps=step_map[row.id]) for row in visible_rows]
    return p3.AutonomousTaskListResponse(items=items, total=len(items))


# 不注册为 AI 工具：触发主动洞察受租户关闭开关（Q44）、预算上限与核准模型网关约束。
async def generate_proactive_insights(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    canvas_id: UUID,
    payload: p3.GenerateProactiveInsightsRequest | None = None,
    clock: UtcClock = utc_now,
    *,
    platform_session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    secret_box: SecretBox,
    engine_pool: TenantEnginePool | None = None,
    inner_model_builder: InnerModelBuilder | None = None,
) -> p3.ProactiveInsightsResponse:
    """经核准模型网关触发画布主动洞察（无跨 I/O 行锁）：租户关闭时立即 403 且零模型调用、不建任务。"""
    # --- Phase 1：短事务预检权限、租户开关、上限、预算与路由 ---
    ctx = (
        await enter_tenant_write_guard(
            ctx,
            platform,
            db,
            required_permission=AI_ASSISTANT_USE,
            clock=clock,
        )
    ).ctx
    account_id, employee_id = _require_autonomous_employee(ctx)
    limits = _read_autonomous_limits(ctx.tenant_id)
    if limits.proactive_insights_disabled:
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            _PROACTIVE_DISABLED_MESSAGE,
            detail={"reason": "proactive_insights_disabled"},
        )

    req = payload if payload is not None else p3.GenerateProactiveInsightsRequest()
    if req.max_steps is not None and req.max_steps > limits.max_steps_limit:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            f"请求的步数上限（{req.max_steps}）超过当前租户允许的最大步数（{limits.max_steps_limit}）",
            detail={"reason": "max_steps_exceeds_tenant_limit", "limit": limits.max_steps_limit},
        )
    if req.token_budget is not None and req.token_budget > limits.token_budget_limit:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            f"请求的令牌预算（{req.token_budget}）超过当前租户允许的最大令牌预算（{limits.token_budget_limit}）",
            detail={"reason": "token_budget_exceeds_tenant_limit", "limit": limits.token_budget_limit},
        )

    canvas_ctx = await _load_autonomous_canvas_context(ctx, db, platform, canvas_id)
    _assert_model_ceiling_allows_exploration(
        canvas_ctx.model_access_level_ceiling,
        denied_reason=canvas_ctx.model_denied_reason,
        denied_message=canvas_ctx.model_denied_message,
    )

    effective_max_steps = min(req.max_steps if req.max_steps is not None else 2, limits.max_steps_limit)
    effective_token_budget = min(req.token_budget if req.token_budget is not None else 4000, limits.token_budget_limit)
    goal = req.goal or f"主动巡检画布「{canvas_ctx.canvas.name}」的口径、潜在异常与分析建议"

    working_plan = copy.deepcopy(canvas_ctx.canvas.definition)
    preflight_tokens = _min_step_preflight_tokens()
    if preflight_tokens > effective_token_budget:
        raise AppError(
            ErrorCode.ANALYSIS_LIMIT,
            "当前主动洞察令牌预算不足以执行结构巡检",
            detail={"reason": "budget_exhausted", "min_preflight_tokens": preflight_tokens},
        )

    raw_route = await resolve_scene_route(
        platform,
        db,
        tenant_id=ctx.tenant_id,
        scene=AiScene.ANALYSIS_CHAT,
        app_env=settings.app_env,
        secret_box=secret_box,
        allow_backup_only=True,
    )
    route = _align_route_for_canvas(raw_route, canvas_ctx)
    validate_autonomous_prompt_version(route.prompt_version)
    expected_canvas_version = int(canvas_ctx.canvas.version)
    decision_context, codebook = _build_autonomous_decision_context(
        mode="proactive_insight",
        goal=goal,
        instruction=None,
        requested_action=None,
        requested_source_node_id=None,
        requested_source_port=None,
        working_plan=working_plan,
        canvas_ctx=canvas_ctx,
        effective_ceiling=canvas_ctx.model_access_level_ceiling,
        used_steps=0,
        max_steps=effective_max_steps,
        completed_steps=(),
    )
    await db.rollback()
    await platform.rollback()

    # --- Phase 2：无数据库锁状态下调用核准模型生成主动洞察 ---
    ai_run_id = uuid4()
    decision_result = await _invoke_autonomous_model_decision(
        ctx=ctx,
        account_id=account_id,
        employee_id=employee_id,
        canvas_id=canvas_id,
        task_id=None,
        ai_run_id=ai_run_id,
        route=route,
        decision_context=decision_context,
        platform_session_factory=platform_session_factory,
        engine_pool=engine_pool,
        clock=clock,
        inner_model_builder=inner_model_builder,
    )

    # --- Phase 3：短事务重验开关与权限后落盘任务、步骤与分级发现 ---
    ctx = (
        await enter_tenant_write_guard(
            ctx,
            platform,
            db,
            required_permission=AI_ASSISTANT_USE,
            clock=clock,
        )
    ).ctx
    limits_live = _read_autonomous_limits(ctx.tenant_id)
    if limits_live.proactive_insights_disabled:
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            _PROACTIVE_DISABLED_MESSAGE,
            detail={"reason": "proactive_insights_disabled"},
        )
    canvas_ctx_live = await _load_autonomous_canvas_context(ctx, db, platform, canvas_id)
    _assert_model_ceiling_allows_exploration(
        canvas_ctx_live.model_access_level_ceiling,
        denied_reason=canvas_ctx_live.model_denied_reason,
        denied_message=canvas_ctx_live.model_denied_message,
    )

    if int(canvas_ctx_live.canvas.version) != expected_canvas_version:
        raise AppError(
            ErrorCode.OBJECT_VERSION_CONFLICT,
            "画布在主动洞察生成期间已发生变更，已放弃写入，请重新触发主动洞察",
            detail={
                "reason": "canvas_version_conflict",
                "expected_canvas_version": expected_canvas_version,
                "current_canvas_version": int(canvas_ctx_live.canvas.version),
            },
        )

    plan_before = copy.deepcopy(canvas_ctx_live.canvas.definition)
    resolved_action, plan_after, summary, step_findings, evidence, _ = _apply_model_decision_to_plan(
        working_plan=plan_before,
        decision=decision_result.decision,
        decision_result=decision_result,
        codebook=codebook,
        ai_run_id=ai_run_id,
        step_no=1,
        goal=goal,
        instruction=None,
        requested_action=None,
        explicit_source_node_id=None,
        explicit_source_port=None,
        canvas_ctx=canvas_ctx_live,
        effective_ceiling=canvas_ctx_live.model_access_level_ceiling,
    )
    actual_tokens = max(0, int(decision_result.input_tokens)) + max(0, int(decision_result.output_tokens))
    proactive_status = (
        AnalysisAutonomousStatus.BUDGET_EXHAUSTED.value
        if actual_tokens >= effective_token_budget
        else AnalysisAutonomousStatus.COMPLETED.value
    )

    now = read_clock(clock)
    task = AnalysisAutonomousTask(
        id=uuid4(),
        canvas_id=canvas_ctx_live.canvas.id,
        project_id=canvas_ctx_live.canvas.project_id,
        goal=goal,
        mode=AnalysisAutonomousMode.PROACTIVE_INSIGHT.value,
        status=proactive_status,
        max_steps=effective_max_steps,
        used_steps=1,
        token_budget=effective_token_budget,
        used_tokens=actual_tokens,
        estimated_cost_micro_usd=0,
        model_access_level_ceiling=canvas_ctx_live.model_access_level_ceiling.value,
        working_plan_json=plan_after,
        base_canvas_version=int(canvas_ctx_live.canvas.version),
        findings_json=[item.model_dump(mode="json") for item in step_findings],
        applied_to_draft=False,
        owner_account_id=account_id,
        owner_employee_id=employee_id,
        version=1,
        created_at=now,
        updated_at=now,
        finished_at=now,
    )
    db.add(task)
    await db.flush()

    db.add(
        AnalysisAutonomousStep(
            id=uuid4(),
            task_id=task.id,
            step_no=1,
            action_kind=resolved_action,
            status=AnalysisAutonomousStepStatus.COMPLETED.value,
            summary=summary,
            plan_before_json=plan_before,
            plan_after_json=plan_after,
            evidence_json=evidence,
            tokens_used=actual_tokens,
            created_at=now,
        )
    )
    await db.flush()

    await _audit_autonomous_task(
        db,
        account_id=account_id,
        employee_id=employee_id,
        task=task,
        operation="proactive_insight",
    )
    resp = p3.ProactiveInsightsResponse(
        disabled=False,
        canvas_id=canvas_ctx_live.canvas.id,
        findings=step_findings,
        task_id=task.id,
    )
    await db.commit()
    return resp


# 不注册为 AI 工具：只读查询主动洞察结果，关闭时固定返回 disabled=True, findings=[]。
async def get_proactive_insights(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    canvas_id: UUID,
) -> p3.ProactiveInsightsResponse:
    """只读查询画布主动洞察结果；租户关闭主动洞察时返回 disabled=True 与空发现列表。"""
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)
    account_id, employee_id = _require_autonomous_employee(ctx)
    await _load_autonomous_canvas_context(ctx, db, platform, canvas_id)

    limits = _read_autonomous_limits(ctx.tenant_id)
    if limits.proactive_insights_disabled:
        return p3.ProactiveInsightsResponse(
            disabled=True,
            canvas_id=canvas_id,
            findings=[],
            task_id=None,
        )

    latest = await db.scalar(
        sa.select(AnalysisAutonomousTask)
        .where(
            AnalysisAutonomousTask.canvas_id == canvas_id,
            AnalysisAutonomousTask.owner_account_id == account_id,
            AnalysisAutonomousTask.owner_employee_id == employee_id,
            AnalysisAutonomousTask.mode == AnalysisAutonomousMode.PROACTIVE_INSIGHT.value,
            AnalysisAutonomousTask.status != AnalysisAutonomousStatus.FAILED.value,
        )
        .order_by(AnalysisAutonomousTask.created_at.desc(), AnalysisAutonomousTask.id.desc())
        .limit(1)
    )
    if latest is None:
        return p3.ProactiveInsightsResponse(
            disabled=False,
            canvas_id=canvas_id,
            findings=[],
            task_id=None,
        )
    return p3.ProactiveInsightsResponse(
        disabled=False,
        canvas_id=canvas_id,
        findings=_parse_findings(latest.findings_json or ()),
        task_id=latest.id,
    )


# 不注册为 AI 工具：AI 预算与用量汇总仅限受权面板查询，不暴露给模型调用。
async def get_autonomous_budget_summary(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    project_id: UUID | None = None,
    canvas_id: UUID | None = None,
) -> p3.AutonomousBudgetSummaryResponse:
    """按租户/项目/画布聚合 AI 自主探索任务计数、已消耗步数、Token 与估算成本（Q54）。"""
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)
    account_id, employee_id = _require_autonomous_employee(ctx)
    require_permission(ctx, ANALYSIS_CANVAS_READ)
    limits = _read_autonomous_limits(ctx.tenant_id)

    if canvas_id is not None:
        canvas_ctx = await _load_autonomous_canvas_context(ctx, db, platform, canvas_id)
        if project_id is not None and canvas_ctx.canvas.project_id != project_id:
            raise AppError(ErrorCode.NOT_FOUND, _CANVAS_UNAVAILABLE_MESSAGE)
    elif project_id is not None:
        proj = await evaluate_project_access(db, ctx=ctx, project_id=project_id)
        if not proj.can_read:
            raise AppError(ErrorCode.NOT_FOUND, "分析项目不存在")

    clauses = []
    if canvas_id is not None:
        clauses.append(AnalysisAutonomousTask.canvas_id == canvas_id)
    elif project_id is not None:
        clauses.append(AnalysisAutonomousTask.project_id == project_id)

    all_rows = list((await db.scalars(sa.select(AnalysisAutonomousTask).where(*clauses))).all())

    # 未指定画布/项目时仅纳入当前用户有权可见的资产（本人任务或所属可读项目任务），防止跨私有项目泄露计数。
    visible_rows: list[AnalysisAutonomousTask] = []
    project_read_cache: dict[UUID, bool] = {}
    for row in all_rows:
        if canvas_id is not None or project_id is not None:
            visible_rows.append(row)
            continue
        if row.owner_employee_id == employee_id and row.owner_account_id == account_id:
            visible_rows.append(row)
            continue
        if row.project_id is not None:
            can_read_proj = project_read_cache.get(row.project_id)
            if can_read_proj is None:
                can_read_proj = (await evaluate_project_access(db, ctx=ctx, project_id=row.project_id)).can_read
                project_read_cache[row.project_id] = can_read_proj
            if can_read_proj:
                visible_rows.append(row)

    step_map: dict[UUID, list[AnalysisAutonomousStep]] = {row.id: [] for row in visible_rows}
    if visible_rows:
        budget_steps = (
            await db.scalars(
                sa.select(AnalysisAutonomousStep)
                .where(AnalysisAutonomousStep.task_id.in_([row.id for row in visible_rows]))
                .order_by(AnalysisAutonomousStep.step_no.asc(), AnalysisAutonomousStep.id.asc())
            )
        ).all()
        for st in budget_steps:
            step_map[st.task_id].append(st)

    status_counts: dict[str, int] = {
        AnalysisAutonomousStatus.RUNNING.value: 0,
        AnalysisAutonomousStatus.PAUSED.value: 0,
        AnalysisAutonomousStatus.COMPLETED.value: 0,
        AnalysisAutonomousStatus.STOPPED.value: 0,
        AnalysisAutonomousStatus.BUDGET_EXHAUSTED.value: 0,
        AnalysisAutonomousStatus.FAILED.value: 0,
    }
    total_used_steps = 0
    total_used_tokens = 0
    total_actual_tokens = 0
    total_legacy_estimated_tokens = 0
    total_actual_cost_cny = Decimal("0")
    total_cost = 0
    personal_used_steps = 0
    personal_used_tokens = 0
    personal_actual_tokens = 0
    personal_legacy_estimated_tokens = 0
    personal_actual_cost_cny = Decimal("0")
    personal_cost = 0
    personal_running = 0
    personal_completed = 0
    actual_metered_tasks = 0
    legacy_estimated_tasks = 0

    for row in visible_rows:
        if row.status in status_counts:
            status_counts[row.status] += 1
        steps_used = int(row.used_steps)
        tokens_used = int(row.used_tokens)
        cost_used = int(row.estimated_cost_micro_usd)
        row_steps = step_map.get(row.id, ())

        row_actual_tokens = 0
        row_legacy_tokens = 0
        row_actual_cny = Decimal("0")
        has_actual_step = False
        has_legacy_step = False
        for st in row_steps:
            ev = st.evidence_json if isinstance(st.evidence_json, dict) else {}
            st_tokens = int(st.tokens_used)
            if ev.get("tokens_accounting_mode") == "actual":
                has_actual_step = True
                row_actual_tokens += st_tokens
                row_actual_cny += _parse_cost_cny(ev.get("gateway_cost_cny")) or Decimal("0")
            else:
                has_legacy_step = True
                row_legacy_tokens += st_tokens
        if not row_steps and tokens_used > 0:
            if cost_used > 0:
                has_legacy_step = True
                row_legacy_tokens = tokens_used
            else:
                has_actual_step = True
                row_actual_tokens = tokens_used

        if has_actual_step:
            actual_metered_tasks += 1
        elif has_legacy_step:
            legacy_estimated_tasks += 1

        total_used_steps += steps_used
        total_used_tokens += tokens_used
        total_actual_tokens += row_actual_tokens
        total_legacy_estimated_tokens += row_legacy_tokens
        total_actual_cost_cny += row_actual_cny
        total_cost += cost_used
        if row.owner_employee_id == employee_id and row.owner_account_id == account_id:
            personal_used_steps += steps_used
            personal_used_tokens += tokens_used
            personal_actual_tokens += row_actual_tokens
            personal_legacy_estimated_tokens += row_legacy_tokens
            personal_actual_cost_cny += row_actual_cny
            personal_cost += cost_used
            if row.status == AnalysisAutonomousStatus.RUNNING.value:
                personal_running += 1
            elif row.status == AnalysisAutonomousStatus.COMPLETED.value:
                personal_completed += 1

    tokens_is_estimated = legacy_estimated_tasks > 0 and actual_metered_tasks == 0
    return p3.AutonomousBudgetSummaryResponse(
        max_steps_limit=limits.max_steps_limit,
        token_budget_limit=limits.token_budget_limit,
        proactive_insights_disabled=limits.proactive_insights_disabled,
        project_id=project_id,
        canvas_id=canvas_id,
        total_tasks=len(visible_rows),
        running_tasks=status_counts[AnalysisAutonomousStatus.RUNNING.value],
        paused_tasks=status_counts[AnalysisAutonomousStatus.PAUSED.value],
        completed_tasks=status_counts[AnalysisAutonomousStatus.COMPLETED.value],
        stopped_tasks=status_counts[AnalysisAutonomousStatus.STOPPED.value],
        budget_exhausted_tasks=status_counts[AnalysisAutonomousStatus.BUDGET_EXHAUSTED.value],
        failed_tasks=status_counts[AnalysisAutonomousStatus.FAILED.value],
        total_used_steps=total_used_steps,
        total_used_tokens=total_used_tokens,
        total_actual_tokens=total_actual_tokens,
        total_legacy_estimated_tokens=total_legacy_estimated_tokens,
        total_actual_cost_cny=_format_cost_cny(total_actual_cost_cny),
        total_estimated_cost_micro_usd=total_cost,
        personal_used_steps=personal_used_steps,
        personal_used_tokens=personal_used_tokens,
        personal_actual_tokens=personal_actual_tokens,
        personal_legacy_estimated_tokens=personal_legacy_estimated_tokens,
        personal_actual_cost_cny=_format_cost_cny(personal_actual_cost_cny),
        personal_estimated_cost_micro_usd=personal_cost,
        personal_running_tasks=personal_running,
        personal_completed_tasks=personal_completed,
        actual_metered_tasks=actual_metered_tasks,
        legacy_estimated_tasks=legacy_estimated_tasks,
        tokens_is_estimated=tokens_is_estimated,
    )


__all__ = [
    "apply_task_to_draft",
    "generate_proactive_insights",
    "get_autonomous_budget_summary",
    "get_autonomous_task",
    "get_proactive_insights",
    "list_autonomous_tasks",
    "pause_autonomous_task",
    "resume_autonomous_task",
    "start_autonomous_task",
    "step_autonomous_task",
    "stop_autonomous_task",
    "undo_last_step",
]
