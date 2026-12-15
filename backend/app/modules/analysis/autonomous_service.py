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
from dataclasses import dataclass
from typing import Any, Final, cast
from uuid import UUID, uuid4

import sqlalchemy as sa
from pydantic import JsonValue
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import TenantAuditAction, TenantContext, write_tenant_audit
from app.auth.analysis_access import evaluate_dataset_access, evaluate_project_access
from app.auth.authorization import align_read_grants_to_snapshot
from app.auth.guard import UtcClock, enter_tenant_write_guard, read_clock, utc_now
from app.auth.permissions import AI_ASSISTANT_USE, ANALYSIS_CANVAS_MANAGE, ANALYSIS_CANVAS_READ
from app.auth.tenant_audit import TenantAuditActorType, TenantAuditOutcome
from app.core.config_registry import (
    ANALYSIS_AUTONOMOUS_MAX_STEPS_KEY,
    ANALYSIS_AUTONOMOUS_TOKEN_BUDGET_KEY,
    ANALYSIS_PROACTIVE_INSIGHTS_DISABLED_KEY,
)
from app.core.config_store import ConfigStoreNotReady, get_tenant_config_value
from app.core.errors import AppError, ErrorCode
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
from app.engine.analytics.nodes import DatasetNode, ExcelNode
from app.engine.analytics.plan import Parameter, Plan
from app.modules.analysis import phase3_autonomous_schemas as p3
from app.modules.analysis import schemas as dto
from app.modules.analysis.model_access import (
    ModelAccessCandidate,
    SourceAccessInput,
    build_model_candidate_from_route_target,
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

# 估算单价：3 微美元 / Token（即 $3.00 / 1M Tokens，整数微美元避免浮点误差）
_ESTIMATED_MICRO_USD_PER_TOKEN: Final[int] = 3

# 默认自主探索动作推进序列
_DEFAULT_ACTION_SEQUENCE: Final[tuple[p3.AutonomousActionKind, ...]] = (
    "profile_schema",
    "add_summary",
    "add_anomaly_check",
    "add_forecast",
    "synthesize_findings",
)

# 各类探索动作的基础 Token 消耗（确定性估算，保障 1000 Token 最小预算可精确验证预算拦截）
_ACTION_BASE_TOKENS: Final[dict[p3.AutonomousActionKind, int]] = {
    "profile_schema": 450,
    "add_summary": 650,
    "add_anomaly_check": 750,
    "add_forecast": 850,
    "synthesize_findings": 600,
}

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


def _serialize_step(row: AnalysisAutonomousStep) -> p3.AutonomousStepItem:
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
        estimated_cost_micro_usd=int(row.estimated_cost_micro_usd),
        model_access_level_ceiling=parse_model_access_level(row.model_access_level_ceiling),
        working_plan_json=copy.deepcopy(row.working_plan_json),
        base_canvas_version=int(row.base_canvas_version),
        findings=_parse_findings(row.findings_json or ()),
        applied_to_draft=bool(row.applied_to_draft),
        owner_employee_id=row.owner_employee_id,
        version=int(row.version),
        steps=[_serialize_step(s) for s in steps],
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


def _estimate_step_tokens(
    action_kind: p3.AutonomousActionKind,
    *,
    working_plan: dict[str, Any],
    instruction: str | None,
) -> int:
    base = _ACTION_BASE_TOKENS[action_kind]
    node_count = len(working_plan.get("nodes", [])) if isinstance(working_plan.get("nodes"), list) else 0
    instruction_extra = min(len(instruction) * 2, 400) if instruction else 0
    return base + node_count * 25 + instruction_extra


def _choose_next_action(completed_steps: Sequence[AnalysisAutonomousStep]) -> p3.AutonomousActionKind:
    completed_kinds = [step.action_kind for step in completed_steps]
    for candidate in _DEFAULT_ACTION_SEQUENCE:
        if candidate not in completed_kinds:
            return candidate
    return _DEFAULT_ACTION_SEQUENCE[len(completed_kinds) % len(_DEFAULT_ACTION_SEQUENCE)]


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
# 白名单放行词表：仅剥离纯语法虚词、分析动作词与聚合/端口/统计操作词；
# 经列名/来源名遮蔽与白名单剥离后，凡残余任何中文业务片段一律要求用户澄清，彻底消除黑名单引导动词绕过。
_ALLOWED_CN_WHITELIST_TERMS: Final[tuple[str, ...]] = tuple(
    sorted(
        {
            # 复合动作、问句与统计术语（按长度降序优先匹配）
            "是否有异常",
            "有没有异常",
            "异常检测",
            "异常监测",
            "异常分位",
            "异常排查",
            "异常核查",
            "异常筛查",
            "异常波动",
            "异常记录",
            "异常值",
            "异常点",
            "趋势预测",
            "走势预测",
            "移动平均",
            "去重人数",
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
            "记录数",
            "总人数",
            "总行数",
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
            "分类",
            "切片",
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
            "人数",
            "行数",
            "条数",
            "笔数",
            "次数",
            "计数",
            "数量",
            "异常",
            "离群",
            "高位",
            "低位",
            "高值",
            "低值",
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
            "未命中",
            "不命中",
            "命中",
            "未匹配",
            "不匹配",
            "匹配",
            "分流",
            "分支",
            "端口",
            "结果",
            "上游",
            "前置",
            "当前",
            "全局",
            "全表",
            "全量",
            "全部",
            "所有",
            "数据",
            "明细",
            "结构",
            "分布",
            "维度",
            "度量",
            "指标",
            "字段",
            "表格",
            "图表",
            "节点",
            "来源",
            "步骤",
            "任务",
            "画布",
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
            "分别",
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
            "情况",
            "表现",
            "变化",
            "波动",
            # 单字纯介词、动词与语气助词（严禁纳入易吞没业务词根的单字）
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
        },
        key=len,
        reverse=True,
    )
)
_ALLOWED_CN_WHITELIST_RE: Final[re.Pattern[str]] = re.compile(
    "|".join(re.escape(term) for term in _ALLOWED_CN_WHITELIST_TERMS)
)
_CN_FRAGMENT_RE: Final[re.Pattern[str]] = re.compile(r"[\u4e00-\u9fff]+")
_EXPLICIT_NUMERIC_AGG_OP_RE: Final[re.Pattern[str]] = re.compile(
    r"平均|均值|总和|求和|加总|合计|总额|总计|最大|最高|峰值|最小|最低|\b(?:avg|mean|sum|min|max)\b",
    re.IGNORECASE,
)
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


def _infer_agg_op(text: str | None) -> str:
    if not text:
        return "sum"
    lowered = text.lower()
    if re.search(r"平均|均值|\bavg\b|\bmean\b", lowered):
        return "avg"
    if re.search(r"最大|最高|峰值|\bmax\b", lowered):
        return "max"
    if re.search(r"最小|最低|\bmin\b", lowered):
        return "min"
    if re.search(r"总和|求和|加总|合计|总额|总计|\bsum\b", lowered):
        return "sum"
    if re.search(r"计数|条数|笔数|次数|\bcount\b", lowered):
        return "count"
    return "sum"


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
    return up_dims, up_measures, up_person


def _has_department_column(columns: Sequence[str]) -> bool:
    for col in columns:
        lower = col.lower()
        if lower in _DEPARTMENT_COL_HINTS or "department" in lower or "dept" in lower or "部门" in col:
            return True
    return False


def _extract_unmatched_chinese_terms(
    text: str,
    *,
    known_columns: Sequence[str],
    ignored_phrases: Sequence[str],
    already_unknown: Sequence[str],
) -> list[str]:
    """白名单放行式检测：遮蔽已精确命中的列名/来源名/节点 ID 并剥离纯语法与操作白名单后，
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

    stripped = _ALLOWED_CN_WHITELIST_RE.sub(";", masked)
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
    agg_op = _infer_agg_op(instruction if (instruction and instruction.strip()) else goal)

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
            bound_agg_op=agg_op,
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
    else:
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
    chosen_known_cols = list(dict.fromkeys([*chosen_dims, *chosen_measures, *agg_aliases]))

    # 当未传步骤指令（instruction 为空）时，对探索目标 goal 同样执行白名单式残余中文业务词检测，
    # 彻底阻断“只写 goal 含中文业务词时静默退化为 count 或错绑上游指标”。
    if not has_instruction and goal.strip():
        _check_unmatched_cn_terms(
            goal,
            label="探索目标",
            known_cols=chosen_known_cols,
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
        probe_op_text = instruction if (instruction and instruction.strip()) else goal
        is_person_summary = chosen_person or canvas_ctx.person_related
        if not is_person_summary and not bound_measures and _EXPLICIT_NUMERIC_AGG_OP_RE.search(probe_op_text):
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
            for m_item in agg_measures_cfg or ():
                if not isinstance(m_item, dict):
                    continue
                alias = m_item.get("alias")
                col = m_item.get("column")
                if isinstance(alias, str) and (alias == req_metric or col == req_metric):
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
    latest_analytical = _find_latest_node_of_types(nodes, {"window_stats", "aggregate", "sort", "dataset", "excel"})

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

    if action_kind == "profile_schema":
        summary = (
            f"已完成画布结构盘点：识别 {canvas_ctx.source_count} 个受权来源、"
            f"{len(dims)} 个维度列与 {len(measures)} 个度量列（模型访问上限：{ceiling_zh}）"
        )
        findings.append(
            p3.AutonomousFindingItem(
                category="fact",
                title="画布输入结构已核验",
                detail=(
                    f"工作副本基于正式画布第 {canvas_ctx.canvas.version} 版拷贝，"
                    f"包含 {len(nodes)} 个节点、{len(edges)} 条连线、"
                    f"{len(dims)} 个可见维度与 {len(measures)} 个可见度量。"
                ),
                evidence_node_id=source_node_id,
                confidence="high",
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
                )
            )
        else:
            findings.append(
                p3.AutonomousFindingItem(
                    category="limitation",
                    title="未执行实时明细前的口径边界",
                    detail=(
                        f"当前步骤仅基于受权元数据与画布拓扑完成盘点（模型访问上限：{ceiling_zh}），"
                        "具体业务数值须在运行受权节点并核对口径后确认。"
                    ),
                    evidence_node_id=source_node_id,
                    confidence="medium",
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
        summary = f"已在工作副本追加汇总节点 {added_node_id}（{group_desc}，度量：{measure_desc}）{instruction_suffix}"
        findings.append(
            p3.AutonomousFindingItem(
                category="statistical_finding",
                title="已构建分组汇总分析分支",
                detail=(
                    f"围绕目标「{goal[:80]}」在工作副本新增汇总节点 {added_node_id}，"
                    f"采用{group_desc}计算{measure_desc}，便于比较各业务切片的体量差异。"
                ),
                evidence_node_id=added_node_id,
                confidence="medium",
            )
        )
        findings.append(
            p3.AutonomousFindingItem(
                category="hypothesis",
                title="待验证的业务头部集中假设",
                detail=(
                    f"初步假设：{group_desc}后的核心指标可能集中在少数关键分组；"
                    "该判断仅为探索假设，须执行节点并复核汇总事实后确认。"
                ),
                evidence_node_id=added_node_id,
                confidence="low",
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
        detail_text = f"基于上游节点 {parent_id} 的数值列「{target_measure}」计算降序百分位排名，定位高位离群切片。"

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
        summary = f"已在工作副本追加异常监测节点 {added_node_id}{instruction_suffix}"
        findings.append(
            p3.AutonomousFindingItem(
                category="statistical_finding",
                title="已配置高位异常分位筛查节点",
                detail=detail_text,
                evidence_node_id=added_node_id,
                confidence="medium",
            )
        )
        findings.append(
            p3.AutonomousFindingItem(
                category="hypothesis",
                title="异常峰值可能由结构性波动或口径变更导致",
                detail="待核实假设：位于最高分位的异常记录可能源自短期促销、区域集中或统计口径变化，需人工核查原始来源。",
                evidence_node_id=added_node_id,
                confidence="low",
            )
        )

    elif action_kind == "add_forecast":
        parent_node = binding.parent_node
        parent_edge_port = source_port
        if parent_node is None or not binding.bound_measures:
            hint = _format_available_columns_hint(dims, measures)
            _raise_field_clarification(
                f"趋势预测步骤必须绑定明确的数值指标列（{hint}）",
                available_dimensions=dims,
                available_measures=measures,
                source_node_id=source_node_id,
            )
            raise AssertionError("unreachable")

        parent_id = str(parent_node["id"])
        target_measure = binding.bound_measures[0]
        added_node_id = _next_unique_key(existing_node_ids, "auto_fcst", step_no)
        edge_id = _next_unique_key(existing_edge_ids, "auto_edge", step_no)

        nodes.append(
            {
                "id": added_node_id,
                "type": "window_stats",
                "label": "自主趋势移动平均",
                "config_version": 1,
                "config": {
                    "metric": "moving_avg",
                    "value_column": target_measure,
                    "window_size": 3,
                    "min_samples": 1,
                    "output_column": f"{target_measure}_ma3",
                },
            }
        )
        trend_detail = f"对「{target_measure}」构造 3 期移动平均平滑基线，用于观察中期走势与偏离幅度。"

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
        summary = f"已在工作副本追加趋势平滑预测基线节点 {added_node_id}{instruction_suffix}"
        findings.append(
            p3.AutonomousFindingItem(
                category="statistical_finding",
                title="已建立移动平均趋势基线",
                detail=trend_detail,
                evidence_node_id=added_node_id,
                confidence="medium",
            )
        )
        findings.append(
            p3.AutonomousFindingItem(
                category="limitation",
                title="外推趋势适用边界说明",
                detail="移动平均平滑仅反映既有样本区间内的惯性走势，不自动代表外部环境突变后的未来确定结果。",
                evidence_node_id=added_node_id,
                confidence="high",
            )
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
        summary = f"已完成阶段性结论汇总与工作副本核查建议（共 {len(nodes)} 个节点）{instruction_suffix}"
        findings.append(
            p3.AutonomousFindingItem(
                category="fact",
                title="工作副本与正式画布保持严格隔离",
                detail=(
                    f"当前工作副本共包含 {len(nodes)} 个节点与 {len(edges)} 条连线，"
                    f"正式画布仍保持第 {canvas_ctx.canvas.version} 版未改动。"
                ),
                evidence_node_id=evidence_anchor,
                confidence="high",
            )
        )
        findings.append(
            p3.AutonomousFindingItem(
                category="recommendation",
                title="核查工作副本后再写入个人草稿",
                detail=(
                    "建议逐一核查工作副本新增的汇总与窗口节点配置，确认口径无误后执行「写入个人草稿」，"
                    "再在正式画布编辑器中运行验收并显式保存。"
                ),
                evidence_node_id=evidence_anchor,
                confidence="high",
            )
        )
        findings.append(
            p3.AutonomousFindingItem(
                category="limitation",
                title="自主探索边界与人工复核要求",
                detail=(
                    f"本次探索受租户预算与「{ceiling_zh}」模型访问上限约束；"
                    "所有标记为假设与建议的条目均须由业务人员结合实际数据运行结果复核后采纳。"
                ),
                evidence_node_id=evidence_anchor,
                confidence="high",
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
        "used_model_id": str(canvas_ctx.used_model_id) if canvas_ctx.used_model_id is not None else None,
        "used_model_name": canvas_ctx.used_model_name,
        "bound_source_node_id": binding.source_node_id,
        "bound_source_port": binding.source_port,
        "bound_groups": list(binding.bound_groups),
        "bound_measures": list(binding.bound_measures),
        "bound_agg_op": binding.bound_agg_op,
        "person_related": canvas_ctx.person_related,
        "step_findings": [item.model_dump(mode="json") for item in findings],
    }
    return plan_after, summary[:500], findings, evidence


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


# 不注册为 AI 工具：单步推进受服务端预算硬拦截、四档权限重验与工作副本快照约束。
async def step_autonomous_task(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    task_id: UUID,
    payload: p3.StepAutonomousTaskRequest | None = None,
    clock: UtcClock = utc_now,
) -> p3.AutonomousTaskItem:
    """推进单步自主探索：执行前硬拦截步数与 Token 预算，仅修改 working_plan_json 并留存前后快照。"""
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
    action_kind: p3.AutonomousActionKind = (
        req.action_kind if req.action_kind is not None else _choose_next_action(completed_steps)
    )
    estimated_tokens = _estimate_step_tokens(
        action_kind,
        working_plan=task.working_plan_json,
        instruction=req.instruction,
    )

    effective_max_steps = min(int(task.max_steps), limits.max_steps_limit)
    effective_token_budget = min(int(task.token_budget), limits.token_budget_limit)
    now = read_clock(clock)

    if int(task.used_steps) >= effective_max_steps or int(task.used_tokens) + estimated_tokens > effective_token_budget:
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
                "estimated_step_tokens": estimated_tokens,
                "token_budget": effective_token_budget,
            },
        )

    next_step_no = (max((int(s.step_no) for s in existing_steps), default=0)) + 1
    plan_before = copy.deepcopy(task.working_plan_json)
    plan_after, summary, step_findings, evidence = _apply_exploration_step(
        working_plan=plan_before,
        action_kind=action_kind,
        step_no=next_step_no,
        goal=task.goal,
        instruction=req.instruction,
        canvas_ctx=canvas_ctx,
        effective_ceiling=effective_ceiling,
        explicit_source_node_id=req.source_node_id,
        explicit_source_port=req.source_port,
    )

    step = AnalysisAutonomousStep(
        id=uuid4(),
        task_id=task.id,
        step_no=next_step_no,
        action_kind=action_kind,
        status=AnalysisAutonomousStepStatus.COMPLETED.value,
        summary=summary,
        plan_before_json=plan_before,
        plan_after_json=plan_after,
        evidence_json=evidence,
        tokens_used=estimated_tokens,
        created_at=now,
    )
    db.add(step)

    all_steps = [*existing_steps, step]
    task.working_plan_json = plan_after
    task.model_access_level_ceiling = effective_ceiling.value
    task.used_steps = int(task.used_steps) + 1
    task.used_tokens = int(task.used_tokens) + estimated_tokens
    task.estimated_cost_micro_usd = int(task.estimated_cost_micro_usd) + (
        estimated_tokens * _ESTIMATED_MICRO_USD_PER_TOKEN
    )
    task.findings_json = [
        *(task.findings_json or []),
        *(item.model_dump(mode="json") for item in step_findings),
    ]
    task.applied_to_draft = False
    task.version = int(task.version) + 1
    task.updated_at = now
    await db.flush()

    await _audit_autonomous_task(
        db,
        account_id=account_id,
        employee_id=employee_id,
        task=task,
        operation="step",
    )
    item = _serialize_task(task, steps=all_steps)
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


# 不注册为 AI 工具：触发主动洞察受租户关闭开关（Q44）与预算上限控制。
async def generate_proactive_insights(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    canvas_id: UUID,
    payload: p3.GenerateProactiveInsightsRequest | None = None,
    clock: UtcClock = utc_now,
) -> p3.ProactiveInsightsResponse:
    """触发画布主动洞察：若租户关闭主动洞察（analysis.proactive_insights_disabled=True），立即 403 且不建任务。"""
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
    step1_tokens = _estimate_step_tokens("profile_schema", working_plan=working_plan, instruction=None)
    if step1_tokens > effective_token_budget:
        raise AppError(
            ErrorCode.ANALYSIS_LIMIT,
            "当前主动洞察令牌预算不足以执行结构巡检",
            detail={"reason": "budget_exhausted", "estimated_step_tokens": step1_tokens},
        )

    now = read_clock(clock)
    task = AnalysisAutonomousTask(
        id=uuid4(),
        canvas_id=canvas_ctx.canvas.id,
        project_id=canvas_ctx.canvas.project_id,
        goal=goal,
        mode=AnalysisAutonomousMode.PROACTIVE_INSIGHT.value,
        status=AnalysisAutonomousStatus.RUNNING.value,
        max_steps=effective_max_steps,
        used_steps=0,
        token_budget=effective_token_budget,
        used_tokens=0,
        estimated_cost_micro_usd=0,
        model_access_level_ceiling=canvas_ctx.model_access_level_ceiling.value,
        working_plan_json=working_plan,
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

    planned_actions: list[p3.AutonomousActionKind] = ["profile_schema"]
    if effective_max_steps >= 2:
        planned_actions.append("synthesize_findings")

    collected_findings: list[p3.AutonomousFindingItem] = []
    cur_plan = copy.deepcopy(working_plan)
    for idx, action_kind in enumerate(planned_actions, start=1):
        est = _estimate_step_tokens(action_kind, working_plan=cur_plan, instruction=None)
        if int(task.used_tokens) + est > effective_token_budget:
            break
        plan_before = copy.deepcopy(cur_plan)
        plan_after, summary, step_findings, evidence = _apply_exploration_step(
            working_plan=plan_before,
            action_kind=action_kind,
            step_no=idx,
            goal=goal,
            instruction=None,
            canvas_ctx=canvas_ctx,
            effective_ceiling=canvas_ctx.model_access_level_ceiling,
        )
        db.add(
            AnalysisAutonomousStep(
                id=uuid4(),
                task_id=task.id,
                step_no=idx,
                action_kind=action_kind,
                status=AnalysisAutonomousStepStatus.COMPLETED.value,
                summary=summary,
                plan_before_json=plan_before,
                plan_after_json=plan_after,
                evidence_json=evidence,
                tokens_used=est,
                created_at=now,
            )
        )
        cur_plan = plan_after
        collected_findings.extend(step_findings)
        task.used_steps = int(task.used_steps) + 1
        task.used_tokens = int(task.used_tokens) + est
        task.estimated_cost_micro_usd = int(task.estimated_cost_micro_usd) + (est * _ESTIMATED_MICRO_USD_PER_TOKEN)

    task.working_plan_json = cur_plan
    task.findings_json = [item.model_dump(mode="json") for item in collected_findings]
    task.status = AnalysisAutonomousStatus.COMPLETED.value
    task.finished_at = now
    task.updated_at = now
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
        canvas_id=canvas_ctx.canvas.id,
        findings=collected_findings,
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
    total_cost = 0
    personal_used_steps = 0
    personal_used_tokens = 0
    personal_cost = 0
    personal_running = 0
    personal_completed = 0

    for row in visible_rows:
        if row.status in status_counts:
            status_counts[row.status] += 1
        steps_used = int(row.used_steps)
        tokens_used = int(row.used_tokens)
        cost_used = int(row.estimated_cost_micro_usd)
        total_used_steps += steps_used
        total_used_tokens += tokens_used
        total_cost += cost_used
        if row.owner_employee_id == employee_id and row.owner_account_id == account_id:
            personal_used_steps += steps_used
            personal_used_tokens += tokens_used
            personal_cost += cost_used
            if row.status == AnalysisAutonomousStatus.RUNNING.value:
                personal_running += 1
            elif row.status == AnalysisAutonomousStatus.COMPLETED.value:
                personal_completed += 1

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
        total_estimated_cost_micro_usd=total_cost,
        personal_used_steps=personal_used_steps,
        personal_used_tokens=personal_used_tokens,
        personal_estimated_cost_micro_usd=personal_cost,
        personal_running_tasks=personal_running,
        personal_completed_tasks=personal_completed,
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
