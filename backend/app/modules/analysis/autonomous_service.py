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
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Final, cast
from uuid import UUID, uuid4

import sqlalchemy as sa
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
    SourceAccessInput,
    level_rank,
    max_model_access_level,
    min_model_access_level,
    model_access_label_zh,
    parse_model_access_level,
    read_tenant_allowed_model_access_levels,
    read_tenant_model_tier_grants,
    source_purpose_ceiling,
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
class _AutonomousCanvasContext:
    canvas: AnalysisCanvas
    plan: Plan
    can_edit_canvas: bool
    project_archived: bool
    source_node_id: str | None
    dimensions: tuple[str, ...]
    measures: tuple[str, ...]
    person_related: bool
    source_count: int
    model_access_level_ceiling: DatasetModelAccessLevel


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


def _highest_allowed_level_within(
    cap: DatasetModelAccessLevel,
    allowed_set: frozenset[DatasetModelAccessLevel],
) -> DatasetModelAccessLevel:
    eligible = [
        lvl for lvl in allowed_set if lvl is not DatasetModelAccessLevel.NONE and level_rank(lvl) <= level_rank(cap)
    ]
    return max_model_access_level(*eligible) if eligible else DatasetModelAccessLevel.NONE


def _compute_sources_model_ceiling(
    tenant_id: UUID,
    sources: Sequence[SourceAccessInput],
) -> DatasetModelAccessLevel:
    """严格遵循 model_access.py 交集规则计算画布来源在当前租户的模型数据访问档位上限。"""
    tenant_allowed = read_tenant_allowed_model_access_levels(tenant_id)
    model_grants = read_tenant_model_tier_grants(tenant_id)

    if not sources:
        return DatasetModelAccessLevel.NONE

    policy_levels: list[DatasetModelAccessLevel] = []
    for src in sources:
        if src.source_kind == "excel":
            policy_levels.append(DatasetModelAccessLevel.SCHEMA)
        elif src.uses_legacy_object_grants:
            policy_levels.append(
                DatasetModelAccessLevel.SUMMARY if src.protected_summary_available else DatasetModelAccessLevel.SCHEMA
            )
        elif not src.has_explicit_policy:
            policy_levels.append(DatasetModelAccessLevel.NONE)
        else:
            policy_levels.append(src.policy_model_access_level)

    policy_ceiling = min_model_access_level(*policy_levels)
    src_cap = source_purpose_ceiling(sources, purpose="detail_analysis")
    combined_cap = min_model_access_level(policy_ceiling, src_cap)

    if model_grants:
        granted_cap = max_model_access_level(*model_grants.values())
        combined_cap = min_model_access_level(combined_cap, granted_cap)

    return _highest_allowed_level_within(combined_cap, tenant_allowed)


async def _load_autonomous_canvas_context(
    ctx: TenantContext,
    db: AsyncSession,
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
            for col_name, role in visible_fields.items():
                if role == "dimension" and col_name not in seen_dims:
                    seen_dims.add(col_name)
                    dimensions.append(col_name)
                elif role == "measure" and col_name not in seen_measures:
                    seen_measures.add(col_name)
                    measures.append(col_name)
            is_person = (
                bool(definition.external.person_related) if definition.external else definition.kind == "employees"
            )
            if is_person:
                any_person_related = True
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
            for col_name, role in node.config.columns.items():
                if role == "dimension" and col_name not in seen_dims:
                    seen_dims.add(col_name)
                    dimensions.append(col_name)
                elif role == "measure" and col_name not in seen_measures:
                    seen_measures.add(col_name)
                    measures.append(col_name)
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

    ceiling = _compute_sources_model_ceiling(ctx.tenant_id, source_access_inputs)
    return _AutonomousCanvasContext(
        canvas=row,
        plan=plan,
        can_edit_canvas=access.can_edit and not project_archived,
        project_archived=project_archived,
        source_node_id=primary_source_node_id,
        dimensions=tuple(dimensions),
        measures=tuple(measures),
        person_related=any_person_related,
        source_count=len(source_access_inputs),
        model_access_level_ceiling=ceiling,
    )


def _assert_model_ceiling_allows_exploration(ceiling: DatasetModelAccessLevel) -> None:
    if ceiling is DatasetModelAccessLevel.NONE:
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "当前画布来源或租户策略未开放任何模型数据访问档位（禁止外发），无法执行自主探索",
            detail={"reason": "model_access_denied", "ceiling_level": DatasetModelAccessLevel.NONE.value},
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
    canvas_ctx = await _load_autonomous_canvas_context(ctx, db, task.canvas_id)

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


def _measure_from_aggregate_node(agg_node: dict[str, Any] | None) -> str | None:
    if agg_node is None:
        return None
    cfg = agg_node.get("config")
    if not isinstance(cfg, dict):
        return None
    measures = cfg.get("measures")
    if isinstance(measures, list) and measures:
        first = measures[0]
        if isinstance(first, dict) and isinstance(first.get("alias"), str):
            return first["alias"]
    return None


def _apply_exploration_step(
    *,
    working_plan: dict[str, Any],
    action_kind: p3.AutonomousActionKind,
    step_no: int,
    goal: str,
    instruction: str | None,
    canvas_ctx: _AutonomousCanvasContext,
    effective_ceiling: DatasetModelAccessLevel,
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
    source_node = _find_latest_node_of_types(nodes, {"dataset", "excel"})
    source_node_id = str(source_node["id"]) if source_node is not None else canvas_ctx.source_node_id
    latest_agg = _find_latest_node_of_types(nodes, {"aggregate"})
    latest_analytical = _find_latest_node_of_types(nodes, {"window_stats", "aggregate", "sort", "dataset", "excel"})

    ceiling_zh = model_access_label_zh(effective_ceiling)
    dims = canvas_ctx.dimensions
    measures = canvas_ctx.measures
    first_dim = dims[0] if dims else None
    first_measure = measures[0] if measures else None
    instruction_suffix = f"（结合指令：{instruction[:80]}）" if instruction else ""

    findings: list[p3.AutonomousFindingItem] = []
    added_node_id: str | None = None
    summary: str

    if action_kind == "profile_schema":
        # 结构盘点：补齐布局坐标并记录来源、维度、度量与模型外发上限（不破坏现有计算拓扑）。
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

        groups = [first_dim] if first_dim is not None else []
        if canvas_ctx.person_related:
            agg_measures: list[dict[str, Any]] = [{"op": "distinct_person", "column": None, "alias": "person_count"}]
            measure_desc = "去重人数（person_count）"
        elif first_measure is not None:
            agg_measures = [
                {"op": "sum", "column": first_measure, "alias": f"{first_measure}_sum"},
                {"op": "count", "column": None, "alias": "row_count"},
            ]
            measure_desc = f"{first_measure} 求和与记录计数"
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
                "source_port": "output",
                "target": added_node_id,
                "target_port": "main",
                "ordinal": 0,
            }
        )
        positions[added_node_id] = {"x": 80 + len(nodes) * 220, "y": 140}
        group_desc = f"按「{first_dim}」分组" if first_dim else "全局汇总"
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
        # 涉人来源必须在受保护汇总节点之后挂接窗口排序，禁止直连未汇总涉人明细。
        parent_node = latest_agg if canvas_ctx.person_related else (latest_agg or source_node)
        if parent_node is None:
            if source_node_id is None:
                raise AppError(ErrorCode.VALIDATION_FAILED, "工作副本缺少上游节点，无法追加异常检测步骤")
            # 涉人场景且尚无汇总节点时，自动先补挂受保护汇总节点，确保涉人零明细暴露。
            agg_id = _next_unique_key(existing_node_ids, "auto_agg", step_no)
            existing_node_ids.add(agg_id)
            agg_edge_id = _next_unique_key(existing_edge_ids, "auto_edge", step_no)
            existing_edge_ids.add(agg_edge_id)
            parent_node = {
                "id": agg_id,
                "type": "aggregate",
                "label": "保护汇总前置",
                "config_version": 1,
                "config": {
                    "groups": [first_dim] if first_dim else [],
                    "measures": [{"op": "distinct_person", "column": None, "alias": "person_count"}],
                    "display": "table",
                },
            }
            nodes.append(parent_node)
            edges.append(
                {
                    "id": agg_edge_id,
                    "source": source_node_id,
                    "source_port": "output",
                    "target": agg_id,
                    "target_port": "main",
                    "ordinal": 0,
                }
            )
            positions[agg_id] = {"x": 80 + len(nodes) * 220, "y": 140}

        parent_id = str(parent_node["id"])
        target_measure = (
            _measure_from_aggregate_node(parent_node) if parent_node.get("type") == "aggregate" else first_measure
        )
        added_node_id = _next_unique_key(existing_node_ids, "auto_anom", step_no)
        edge_id = _next_unique_key(existing_edge_ids, "auto_edge", step_no)

        if target_measure is not None:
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
        else:
            sort_col = first_dim or "row_count"
            nodes.append(
                {
                    "id": added_node_id,
                    "type": "sort",
                    "label": "自主异常排序核查",
                    "config_version": 1,
                    "config": {"column": sort_col, "descending": True},
                }
            )
            detail_text = f"当前上游缺少数值度量列，已按「{sort_col}」追加降序核查节点辅助筛查极端项。"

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
        parent_node = latest_agg if canvas_ctx.person_related else (latest_agg or source_node)
        if parent_node is None and source_node_id is not None:
            agg_id = _next_unique_key(existing_node_ids, "auto_agg", step_no)
            existing_node_ids.add(agg_id)
            agg_edge_id = _next_unique_key(existing_edge_ids, "auto_edge", step_no)
            existing_edge_ids.add(agg_edge_id)
            parent_node = {
                "id": agg_id,
                "type": "aggregate",
                "label": "保护汇总前置",
                "config_version": 1,
                "config": {
                    "groups": [first_dim] if first_dim else [],
                    "measures": [{"op": "distinct_person", "column": None, "alias": "person_count"}],
                    "display": "table",
                },
            }
            nodes.append(parent_node)
            edges.append(
                {
                    "id": agg_edge_id,
                    "source": source_node_id,
                    "source_port": "output",
                    "target": agg_id,
                    "target_port": "main",
                    "ordinal": 0,
                }
            )
            positions[agg_id] = {"x": 80 + len(nodes) * 220, "y": 140}

        if parent_node is None:
            raise AppError(ErrorCode.VALIDATION_FAILED, "工作副本缺少可用上游节点，无法追加趋势预测步骤")

        parent_id = str(parent_node["id"])
        target_measure = (
            _measure_from_aggregate_node(parent_node) if parent_node.get("type") == "aggregate" else first_measure
        )
        added_node_id = _next_unique_key(existing_node_ids, "auto_fcst", step_no)
        edge_id = _next_unique_key(existing_edge_ids, "auto_edge", step_no)

        if target_measure is not None:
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
        else:
            sort_col = first_dim or "row_count"
            nodes.append(
                {
                    "id": added_node_id,
                    "type": "sort",
                    "label": "自主趋势序列表",
                    "config_version": 1,
                    "config": {"column": sort_col, "descending": False},
                }
            )
            trend_detail = f"当前未检测到可平滑数值列，已按「{sort_col}」升序排列以便核查周期序列。"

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
        # synthesize_findings：收敛当前工作副本并输出可核查终端节点与分层次认识论总结。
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

    evidence = {
        "action_kind": action_kind,
        "added_node_id": added_node_id,
        "node_count_before": len(working_plan.get("nodes") or []),
        "node_count_after": len(nodes),
        "model_access_level_ceiling": effective_ceiling.value,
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

    canvas_ctx = await _load_autonomous_canvas_context(ctx, db, payload.canvas_id)
    _assert_model_ceiling_allows_exploration(canvas_ctx.model_access_level_ceiling)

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
    _assert_model_ceiling_allows_exploration(effective_ceiling)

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
    _assert_model_ceiling_allows_exploration(effective_ceiling)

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
) -> p3.ApplyAutonomousDraftResponse:
    """仅将任务的 working_plan_json 写入调用者个人草稿 AnalysisDraft，绝不修改正式画布 AnalysisCanvas.definition。"""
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
        task_id=task_id,
        account_id=account_id,
        employee_id=employee_id,
    )
    if canvas_ctx.project_archived:
        raise AppError(ErrorCode.PERMISSION_DENIED, "已归档项目不可将自主探索结果写入个人草稿")
    if not canvas_ctx.can_edit_canvas:
        raise AppError(ErrorCode.PERMISSION_DENIED, "无权编辑该画布，无法将探索工作副本写入个人草稿")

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

    parameters = [Parameter.model_validate(p) for p in (canvas_ctx.canvas.parameters or [])]
    draft_content = dto.DraftContent(
        canvas_id=canvas_ctx.canvas.id,
        version=int(canvas_ctx.canvas.version),
        project_id=canvas_ctx.canvas.project_id,
        dataset_versions=ds_vers,
        definition=draft_plan,
        parameters=parameters,
    )
    content_json = draft_content.model_dump(mode="json")

    revision = uuid4()
    existing_draft = await db.scalar(
        sa.select(AnalysisDraft).where(*draft_owner(ctx, canvas_ctx.canvas.id)).with_for_update()
    )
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
    await db.flush()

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
    await _load_autonomous_canvas_context(ctx, db, task.canvas_id)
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
        canvas_ctx = await _load_autonomous_canvas_context(ctx, db, canvas_id)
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
                await _load_autonomous_canvas_context(ctx, db, row.canvas_id)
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

    canvas_ctx = await _load_autonomous_canvas_context(ctx, db, canvas_id)
    _assert_model_ceiling_allows_exploration(canvas_ctx.model_access_level_ceiling)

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
    await _load_autonomous_canvas_context(ctx, db, canvas_id)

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
        canvas_ctx = await _load_autonomous_canvas_context(ctx, db, canvas_id)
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
