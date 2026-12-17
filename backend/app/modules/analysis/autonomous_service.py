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

import asyncio
import contextlib
import copy
import logging
import math
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Final, Literal, NoReturn, cast
from uuid import UUID, uuid4

import sqlalchemy as sa
from pydantic import JsonValue, ValidationError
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
    AutonomousEncodedExecutionEvidence,
    AutonomousEncodedFilterHint,
    AutonomousEncodedGroupMetric,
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
from app.ai.metering import classify_analysis_app_error, record_analysis_model_access
from app.auth import TenantAuditAction, TenantContext, write_tenant_audit
from app.auth.analysis_access import evaluate_dataset_access, evaluate_project_access
from app.auth.analysis_shares import AssetCapabilities
from app.auth.authorization import align_read_grants_to_snapshot, refresh_tenant_grants
from app.auth.guard import UtcClock, enter_tenant_write_guard, read_clock, utc_now, verify_live_tenant_session
from app.auth.permissions import (
    AI_ASSISTANT_USE,
    ANALYSIS_CANVAS_EXECUTE,
    ANALYSIS_CANVAS_MANAGE,
    ANALYSIS_CANVAS_READ,
)
from app.auth.tenant_audit import TenantAuditActorType, TenantAuditOutcome
from app.core.config_registry import (
    ANALYSIS_AUTONOMOUS_MAX_STEPS_KEY,
    ANALYSIS_AUTONOMOUS_TOKEN_BUDGET_KEY,
    ANALYSIS_PROACTIVE_INSIGHTS_DISABLED_KEY,
)
from app.core.config_store import (
    ConfigStoreNotReady,
    ensure_tenant_config_loaded,
    get_active_config_store,
    get_tenant_config_value,
)
from app.core.errors import AppError, ErrorCode, ErrorResponse
from app.core.secret_box import SecretBox
from app.core.settings import Settings
from app.db.ai_enums import AiScene
from app.db.platform.ai import AiModel, AiPlatformSceneRoute, AiProvider
from app.db.tenant.ai import AiTenantSceneRoute
from app.db.tenant.analysis import (
    AnalysisAutonomousMode,
    AnalysisAutonomousStatus,
    AnalysisAutonomousStep,
    AnalysisAutonomousStepStatus,
    AnalysisAutonomousTask,
    AnalysisAutonomousUsageEntry,
    AnalysisCanvas,
    AnalysisDataset,
    AnalysisDraft,
    DatasetModelAccessLevel,
)
from app.db.tenant.departments import Department
from app.db.tenant.employees import Employee
from app.engine.analytics.execution import Execution
from app.engine.analytics.graph import PlanGraph, _subflow_has_code_node
from app.engine.analytics.ml_ops import TsForecastNode
from app.engine.analytics.nodes import (
    AggregateNode,
    DatasetNode,
    ExcelNode,
    FilterNode,
    Node,
    OrgMatchNode,
    PythonNode,
    RatioNode,
    SqlNode,
    StandardizeNode,
    SubflowNode,
)
from app.engine.analytics.plan import Parameter, Plan
from app.engine.analytics.processing import DeduplicateNode
from app.engine.analytics.sandbox import Limits
from app.modules.analysis import phase3_autonomous_schemas as p3
from app.modules.analysis import runs, scope_verify
from app.modules.analysis import schemas as dto
from app.modules.analysis.cache_service import compute_scope_signature_sha256
from app.modules.analysis.model_access import (
    ModelAccessCandidate,
    ModelAccessPurpose,
    SourceAccessInput,
    build_model_candidate_from_route_target,
    ensure_model_target_authorized,
    level_allows,
    level_rank,
    min_model_access_level,
    model_access_label_zh,
    parse_model_access_level,
    read_tenant_allowed_model_access_levels,
    read_tenant_model_tier_grants,
    select_allowed_tier_within_ceiling,
    select_qualified_model_candidate,
)
from app.modules.analysis.model_payloads import (
    AUTONOMOUS_DETAIL_MAX_ROWS,
    AUTONOMOUS_SAMPLE_MAX_ROWS,
    DETAIL_MAX_BYTES,
    SAMPLE_MAX_BYTES,
    ModelDataScopeKind,
    build_sanitized_row_slice,
    decrypt_autonomous_sample_rows,
    detect_autonomous_requested_tier,
    encrypt_autonomous_sample_rows,
    sanitize_rows_for_sealed_storage,
)
from app.modules.analysis.node_evidence import (
    EvidenceContext,
    build_calculation_evidence_ref,
    compute_plan_digest,
)
from app.modules.analysis.org_match_service import capture_org_match_scope_flags, load_org_match_lookups
from app.modules.analysis.validation import (
    all_columns_for_definition,
    analysis_limits,
    authorized_dependencies,
    canvas_access,
    canvases_access_batch,
    collect_source_refs,
    dataset_versions,
    draft_owner,
    evaluate,
    has_permission,
    load_authorized_sources_auto,
    require_permission,
    stored_plan,
    verify_standardize_rule_bindings,
    visible_fields_for_definition,
)
from app.tenancy import TenantEnginePool, open_tenant_session

# 执行前最小必要预检令牌阈值（避免已耗尽或明显不足的预算发出无效外发；执行后按网关实测 Token 严格累计结算）
_MIN_STEP_PREFLIGHT_TOKENS: Final[int] = 250
_COST_CNY_QUANT: Final[Decimal] = Decimal("0.000001")
_MAX_EXECUTION_EVIDENCE_STEPS: Final[int] = 4
_MAX_EXECUTION_EVIDENCE_GROUPS: Final[int] = 20
_AUTONOMOUS_EVIDENCE_TTL: Final[timedelta] = timedelta(minutes=5)
_REDACTED_EXECUTION_NOTICE: Final[str] = "历史实测结果已因当前数据授权或保护策略变更失效并隐藏"
_VALID_EXECUTION_STATUSES: Final[frozenset[str]] = frozenset(
    {
        "executed",
        "plan_only_unexecuted",
        "skipped_temp_excel_no_runtime_input",
        "skipped_no_execute_permission",
        "skipped_unconfirmed_code",
        "cancelled",
        "failed",
    }
)

_CANVAS_UNAVAILABLE_MESSAGE: Final[str] = "画布不可用"
_TASK_NOT_FOUND_MESSAGE: Final[str] = "自主探索任务不存在"
_OWNER_ONLY_MESSAGE: Final[str] = "仅任务发起人可操作该自主探索任务"
_PROACTIVE_DISABLED_MESSAGE: Final[str] = "当前租户已关闭主动分析洞察功能"

# 进程内活跃隔离运行索引（(tenant_id, account_id, employee_id, task_id) -> active run_ids）；
# 用于暂停/终止时同进程即时标取消，跨进程权威取消由 RunTracker.checkpoint() 实时核查本人任务状态兜底。
_ACTIVE_AUTONOMOUS_RUNS: dict[tuple[UUID, UUID, UUID, UUID], set[UUID]] = {}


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
    canvas_version: int = 1
    auth_scope_sha256: str | None = None
    evidence_freshness_sha256: str | None = None
    can_reuse_execution_evidence: bool = False
    hidden_columns: frozenset[str] = frozenset()
    masked_columns: frozenset[str] = frozenset()
    has_temp_excel: bool = False
    tenant_allowed_levels: frozenset[DatasetModelAccessLevel] | None = None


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


async def _compute_autonomous_evidence_freshness(
    ctx: TenantContext,
    db: AsyncSession,
    *,
    canvas_id: UUID,
    canvas_version: int,
    project_id: UUID | None,
    plan: Plan,
    limits: Limits,
) -> tuple[str, str, bool]:
    """计算自主探索隔离执行结果的实时授权范围指纹（auth_scope_sha256）与完整新鲜度指纹（freshness_sha256）。

    - auth_scope_sha256 绑定：租户、账号、员工、项目角色与 run 权限、画布执行权、策略版本、逐域权限/字段级、
      小样本阈值、配置版本、租户模型档位、全部依赖数据集实时 run 行/列范围（含派生上游血缘递归复核）与组织匹配范围；
      任何授权收窄/字段隐藏脱敏/撤权/阈值变化均会改变该签名并立即阻断跨步复用与历史实测数值回读。
    - freshness_sha256 在 auth_scope_sha256 基础上叠加画布版本、数据集版本、文件输入版本与活跃批次 SHA-256、
      派生快照版本、外部绑定、内置员工/部门水位及标准化规则版本；任一数据或版本变更即令前步中间结果失效。
    """
    has_canvas_execute = has_permission(ctx, ANALYSIS_CANVAS_EXECUTE)
    if project_id is not None:
        proj = await evaluate_project_access(db, ctx=ctx, project_id=project_id)
        project_can_run = bool(proj.can_read and proj.can_run)
        project_role = proj.role.value if proj.role is not None else None
        project_archived = bool(proj.archived)
    else:
        project_can_run = True
        project_role = None
        project_archived = False

    grants = ctx.grants.raw
    domains = [(str(d), grants.domain_grant(d)) for d in sorted(grants.domain_ids, key=str)]
    domains.append(("self", grants.self_grant))
    domain_scope = [[key, sorted(g.permissions), sorted(g.field_levels.items())] for key, g in domains]

    config = get_active_config_store()
    config_versions = [config.platform_version, config.tenant_version(ctx.tenant_id)]
    tenant_model_levels = sorted(lvl.value for lvl in read_tenant_allowed_model_access_levels(ctx.tenant_id))

    all_sources_runnable = has_canvas_execute and project_can_run
    auth_datasets: list[dict[str, Any]] = []
    version_datasets: list[dict[str, Any]] = []
    builtin_watermarks: dict[str, list[Any]] = {}

    for ds_id in sorted(plan.dataset_ids):
        ds_row = await db.get(AnalysisDataset, ds_id)
        if ds_row is None:
            all_sources_runnable = False
            auth_datasets.append({"dataset_id": str(ds_id), "runnable": False, "denied_reason": "dataset_missing"})
            continue
        eval_src, denied_reason = await scope_verify.evaluate_source_for_export(
            ctx,
            db,
            ds_row,
            project_id=project_id,
            require_export_operation=False,
        )
        if eval_src is None:
            all_sources_runnable = False
            auth_datasets.append(
                {
                    "dataset_id": str(ds_id),
                    "runnable": False,
                    "denied_reason": denied_reason or "run_denied",
                }
            )
            continue

        auth_datasets.append(
            {
                "dataset_id": str(ds_id),
                "runnable": True,
                "kind": eval_src.definition.kind,
                "row_scope_signature": eval_src.row_scope_signature,
                "field_levels": {col: lvl.value for col, lvl in sorted(eval_src.field_levels.items())},
                "model_access_level": eval_src.policy_access.model_access_level.value,
                "allowed_operations": sorted(eval_src.policy_access.allowed_operations),
            }
        )

        kind = eval_src.definition.kind
        watermark: list[Any] | None = None
        if kind == "employees":
            if "employees" not in builtin_watermarks:
                emp_cnt, emp_max_upd = (
                    await db.execute(sa.select(sa.func.count(Employee.id), sa.func.max(Employee.updated_at)))
                ).one()
                builtin_watermarks["employees"] = [
                    int(emp_cnt or 0),
                    emp_max_upd.isoformat() if emp_max_upd is not None else None,
                ]
            watermark = builtin_watermarks["employees"]
        elif kind == "departments":
            if "departments" not in builtin_watermarks:
                dept_cnt, dept_max_upd = (
                    await db.execute(sa.select(sa.func.count(Department.id), sa.func.max(Department.updated_at)))
                ).one()
                builtin_watermarks["departments"] = [
                    int(dept_cnt or 0),
                    dept_max_upd.isoformat() if dept_max_upd is not None else None,
                ]
            watermark = builtin_watermarks["departments"]

        ext = eval_src.definition.external
        version_datasets.append(
            {
                "dataset_id": str(ds_id),
                "dataset_version": int(eval_src.dataset_version),
                "file_input_version": (
                    int(eval_src.definition.file.input_version) if eval_src.definition.file is not None else None
                ),
                "active_batch_sha256s": list(eval_src.active_batch_sha256s),
                "derived_snapshot_version": (
                    int(eval_src.definition.derived.snapshot_version)
                    if eval_src.definition.derived is not None
                    else None
                ),
                "external_binding": (
                    [str(ext.source_id), ext.table, bool(ext.person_related), sorted(ext.columns.items())]
                    if ext is not None
                    else None
                ),
                "builtin_watermark": watermark,
            }
        )

    org_nodes = [n for n in plan.nodes if isinstance(n, OrgMatchNode)]
    org_match_scope: dict[str, Any]
    if org_nodes:
        needs_emp = any(n.config.mode == "employee_no" for n in org_nodes)
        needs_dept = any(n.config.mode != "employee_no" or n.config.include_primary_department for n in org_nodes)
        org_match_scope = await capture_org_match_scope_flags(
            ctx,
            db,
            needs_employee=needs_emp,
            needs_department=needs_dept,
            execution_permissions=(ANALYSIS_CANVAS_READ, ANALYSIS_CANVAS_EXECUTE),
        )
    else:
        org_match_scope = {"has_org_match": False}

    standardize_rules = sorted(
        (str(n.config.rule_set_id), int(n.config.rule_version))
        for n in plan.nodes
        if isinstance(n, StandardizeNode) and n.config.rule_set_id is not None and n.config.rule_version is not None
    )

    auth_scope_sha256 = compute_scope_signature_sha256(
        {
            "schema_version": 1,
            "tenant_id": str(ctx.tenant_id),
            "account_id": str(ctx.require_human_account_id()),
            "employee_id": str(ctx.employee_id),
            "canvas_id": str(canvas_id),
            "project_id": str(project_id) if project_id is not None else None,
            "project_role": project_role,
            "project_archived": project_archived,
            "project_can_run": project_can_run,
            "has_canvas_execute": has_canvas_execute,
            "auth_policy_revision": ctx.grants.policy_version,
            "plan_permissions": sorted(ctx.plan_permissions),
            "domain_scope": domain_scope,
            "threshold": int(limits.threshold),
            "config_versions": config_versions,
            "tenant_model_levels": tenant_model_levels,
            "datasets": auth_datasets,
            "org_match_scope": org_match_scope,
        }
    )
    freshness_sha256 = compute_scope_signature_sha256(
        {
            "schema_version": 1,
            "auth_scope_sha256": auth_scope_sha256,
            "canvas_version": int(canvas_version),
            "datasets": version_datasets,
            "standardize_rules": standardize_rules,
        }
    )
    return auth_scope_sha256, freshness_sha256, all_sources_runnable


def _parse_iso_datetime(raw: object) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parsed = datetime.fromisoformat(raw.strip())
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _filter_fresh_executed_steps(
    completed_steps: Sequence[AnalysisAutonomousStep],
    *,
    expected_freshness_sha256: str | None,
    allow_reuse: bool,
    now: datetime,
) -> tuple[list[AnalysisAutonomousStep], tuple[int, ...]]:
    """按实时授权范围、数据集版本指纹与 5 分钟 TTL 严格过滤可复用的前步实测结果（任何变化均 Fail-Closed 失效）。"""
    fresh: list[AnalysisAutonomousStep] = []
    stale_step_nos: list[int] = []
    for step in completed_steps:
        ev = step.evidence_json if isinstance(step.evidence_json, dict) else None
        if not ev or not bool(ev.get("nodes_executed", False)):
            continue
        ex = ev.get("execution_summary")
        if not isinstance(ex, dict):
            stale_step_nos.append(int(step.step_no))
            continue
        stored_freshness = ex.get("freshness_sha256")
        expires_at = _parse_iso_datetime(ex.get("freshness_expires_at"))
        is_fresh = (
            allow_reuse
            and bool(expected_freshness_sha256)
            and isinstance(stored_freshness, str)
            and stored_freshness == expected_freshness_sha256
            and expires_at is not None
            and now <= expires_at
        )
        if is_fresh:
            fresh.append(step)
        else:
            stale_step_nos.append(int(step.step_no))
    return fresh, tuple(stale_step_nos)


def _assert_task_canvas_version_current(
    *,
    live_canvas_version: int,
    base_canvas_version: int,
) -> None:
    """强制校验正式画布版本与自主探索任务基线版本一致，防止过期工作副本跨来源继续推进。"""
    if live_canvas_version != base_canvas_version:
        raise AppError(
            ErrorCode.OBJECT_VERSION_CONFLICT,
            (
                f"正式画布已更新至第 {live_canvas_version} 版"
                f"（本探索任务基于第 {base_canvas_version} 版创建），"
                "已阻止基于过期画布版本继续推进，请基于最新画布重新探索"
            ),
            detail={
                "reason": "autonomous_canvas_version_stale",
                "base_canvas_version": base_canvas_version,
                "current_canvas_version": live_canvas_version,
            },
        )


async def _load_autonomous_canvas_context(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    canvas_id: UUID,
    *,
    proven_protected_summary_sources: frozenset[str] = frozenset(),
    working_plan_json: dict[str, Any] | None = None,
    prefetched_canvas: AnalysisCanvas | None = None,
    prefetched_access: AssetCapabilities | None = None,
) -> _AutonomousCanvasContext:
    """实时核对画布读权、项目成员角色、实际工作副本与画布依赖数据集授权及四档上限；越权或非成员返回 404。"""
    require_permission(ctx, ANALYSIS_CANVAS_READ)
    row = (
        prefetched_canvas
        if (prefetched_canvas is not None and prefetched_canvas.id == canvas_id)
        else await db.get(AnalysisCanvas, canvas_id)
    )
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, _CANVAS_UNAVAILABLE_MESSAGE)

    access = prefetched_access if prefetched_access is not None else await canvas_access(ctx, db, row)
    if (
        not access.can_view
        or await authorized_dependencies(ctx, db, row.dataset_ids, project_id=row.project_id) is None
    ):
        raise AppError(ErrorCode.NOT_FOUND, _CANVAS_UNAVAILABLE_MESSAGE)
    if not access.can_interact or (not access.can_run and not access.via_project_role):
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "当前分享权限未开放对该画布执行自主分析探索",
            detail={"reason": "canvas_run_denied" if not access.can_run else "canvas_interact_denied"},
        )

    project_archived = False
    if row.project_id is not None:
        proj = await evaluate_project_access(db, ctx=ctx, project_id=row.project_id)
        if not proj.can_read and not access.via_internal_share:
            raise AppError(ErrorCode.NOT_FOUND, _CANVAS_UNAVAILABLE_MESSAGE)
        project_archived = proj.archived

    try:
        canvas_plan = stored_plan(row)
    except (ValidationError, ValueError, TypeError) as exc:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "画布结构定义已损坏，无法加载自主探索上下文",
            detail={"reason": "autonomous_canvas_plan_corrupted"},
        ) from exc
    if working_plan_json is not None:
        try:
            effective_plan = Plan.model_validate(working_plan_json)
        except (ValidationError, ValueError, TypeError) as exc:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "自主探索工作副本结构已损坏",
                detail={"reason": "autonomous_working_plan_corrupted"},
            ) from exc
        extra_working_ds_ids = effective_plan.dataset_ids - row.dataset_ids
        if (
            extra_working_ds_ids
            and await authorized_dependencies(ctx, db, extra_working_ds_ids, project_id=row.project_id) is None
        ):
            raise AppError(ErrorCode.NOT_FOUND, _CANVAS_UNAVAILABLE_MESSAGE)
    else:
        effective_plan = canvas_plan

    source_access_inputs: list[SourceAccessInput] = []
    source_nodes: list[_AutonomousSourceSpec] = []
    dimensions: list[str] = []
    measures: list[str] = []
    seen_dims: set[str] = set()
    seen_measures: set[str] = set()
    any_person_related = False
    any_temp_excel = False
    hidden_columns: set[str] = set()
    masked_columns: set[str] = set()
    primary_source_node_id: str | None = None
    seen_dataset_ids: set[UUID] = set()

    for node in effective_plan.nodes:
        if isinstance(node, DatasetNode):
            if primary_source_node_id is None:
                primary_source_node_id = node.id
            seen_dataset_ids.add(node.config.dataset_id)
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
            hidden_columns.update(policy_access.hidden_columns)
            hidden_columns.update(policy_access.partially_hidden_columns)
            masked_columns.update(policy_access.masked_columns)
            effective_policy_level = policy_access.model_access_level
            if not policy_access.uses_legacy_object_grants:
                run_access = await evaluate_dataset_access(
                    db,
                    ctx=ctx,
                    dataset=ds_row,
                    target_project_id=row.project_id,
                    required_operation="run",
                    all_columns=all_cols,
                )
                hidden_columns.update(run_access.hidden_columns)
                hidden_columns.update(run_access.partially_hidden_columns)
                masked_columns.update(run_access.masked_columns)
                if run_access.allowed:
                    effective_policy_level = min_model_access_level(
                        effective_policy_level, run_access.model_access_level
                    )
                else:
                    effective_policy_level = min_model_access_level(
                        effective_policy_level, DatasetModelAccessLevel.SCHEMA
                    )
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
            src_id = f"dataset:{ds_row.id}"
            source_access_inputs.append(
                SourceAccessInput(
                    source_id=src_id,
                    source_kind=definition.kind,
                    policy_model_access_level=effective_policy_level,
                    has_explicit_policy=not policy_access.uses_legacy_object_grants,
                    uses_legacy_object_grants=policy_access.uses_legacy_object_grants,
                    person_related=is_person,
                    protected_summary_available=(src_id in proven_protected_summary_sources),
                    has_masked_or_hidden_columns=bool(
                        policy_access.masked_columns
                        or policy_access.hidden_columns
                        or policy_access.partially_hidden_columns
                    ),
                )
            )
        elif isinstance(node, ExcelNode):
            any_temp_excel = True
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

    # 若工作副本与正式画布存在不同数据集，模型外发档位上限额外对正式画布数据集取交集（Fail-Closed）
    ceiling_inputs = list(source_access_inputs)
    if working_plan_json is not None:
        for extra_ds_id in sorted(canvas_plan.dataset_ids - seen_dataset_ids):
            extra_row = await db.get(AnalysisDataset, extra_ds_id)
            if extra_row is None:
                raise AppError(ErrorCode.NOT_FOUND, _CANVAS_UNAVAILABLE_MESSAGE)
            extra_def = dto.DatasetDefinition.model_validate(extra_row.definition)
            extra_pa = await evaluate_dataset_access(
                db,
                ctx=ctx,
                dataset=extra_row,
                target_project_id=row.project_id,
                required_operation="read",
                all_columns=all_columns_for_definition(extra_def),
            )
            if not extra_pa.allowed:
                raise AppError(ErrorCode.NOT_FOUND, _CANVAS_UNAVAILABLE_MESSAGE)
            extra_person = (
                bool(extra_def.external.person_related) if extra_def.external else extra_def.kind == "employees"
            )
            extra_src_id = f"dataset:{extra_row.id}"
            ceiling_inputs.append(
                SourceAccessInput(
                    source_id=extra_src_id,
                    source_kind=extra_def.kind,
                    policy_model_access_level=extra_pa.model_access_level,
                    has_explicit_policy=not extra_pa.uses_legacy_object_grants,
                    uses_legacy_object_grants=extra_pa.uses_legacy_object_grants,
                    person_related=extra_person,
                    protected_summary_available=(extra_src_id in proven_protected_summary_sources),
                    has_masked_or_hidden_columns=bool(
                        extra_pa.masked_columns or extra_pa.hidden_columns or extra_pa.partially_hidden_columns
                    ),
                )
            )

    ceiling, used_model_id, used_model_name, denied_reason, denied_msg = await _resolve_sources_model_access(
        db,
        platform,
        tenant_id=ctx.tenant_id,
        sources=ceiling_inputs,
    )
    (
        auth_scope_sha256,
        evidence_freshness_sha256,
        can_reuse_execution_evidence,
    ) = await _compute_autonomous_evidence_freshness(
        ctx,
        db,
        canvas_id=row.id,
        canvas_version=int(row.version),
        project_id=row.project_id,
        plan=effective_plan,
        limits=analysis_limits(ctx),
    )
    tenant_allowed_levels = read_tenant_allowed_model_access_levels(ctx.tenant_id)
    return _AutonomousCanvasContext(
        canvas=row,
        plan=canvas_plan,
        can_edit_canvas=access.can_edit and not project_archived,
        project_archived=project_archived,
        source_node_id=primary_source_node_id,
        source_nodes=tuple(source_nodes),
        dimensions=tuple(dimensions),
        measures=tuple(measures),
        person_related=any_person_related,
        source_count=len(source_access_inputs),
        model_access_level_ceiling=ceiling,
        source_access_inputs=tuple(ceiling_inputs),
        used_model_id=used_model_id,
        used_model_name=used_model_name,
        model_denied_reason=denied_reason,
        model_denied_message=denied_msg,
        canvas_version=int(row.version),
        auth_scope_sha256=auth_scope_sha256,
        evidence_freshness_sha256=evidence_freshness_sha256,
        can_reuse_execution_evidence=can_reuse_execution_evidence,
        hidden_columns=frozenset(hidden_columns),
        masked_columns=frozenset(masked_columns),
        has_temp_excel=any_temp_excel,
        tenant_allowed_levels=tenant_allowed_levels,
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
    """严格解析可选 UUID 字段：仅 None 或空串返回 None，格式损坏立即 Fail-Fast 报错（BL-041）。"""
    if raw is None:
        return None
    if isinstance(raw, UUID):
        return raw
    if isinstance(raw, str):
        cleaned = raw.strip()
        if not cleaned:
            return None
        try:
            return UUID(cleaned)
        except ValueError as exc:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "自主探索步骤证据中的编号格式已损坏",
                detail={"reason": "autonomous_evidence_uuid_invalid"},
            ) from exc
    raise AppError(
        ErrorCode.VALIDATION_FAILED,
        "自主探索步骤证据中的编号类型无效",
        detail={"reason": "autonomous_evidence_uuid_invalid"},
    )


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


def _serialize_step(
    row: AnalysisAutonomousStep,
    *,
    live_auth_scope_sha256: str | None = None,
    allow_execution_read: bool = True,
) -> tuple[p3.AutonomousStepItem, bool]:
    evidence = copy.deepcopy(row.evidence_json) if isinstance(row.evidence_json, dict) else {}
    nodes_executed = bool(evidence.get("nodes_executed", False))
    raw_exec_status = evidence.get("execution_status")
    execution_status: p3.AutonomousStepExecutionStatus | None = (
        cast(p3.AutonomousStepExecutionStatus, raw_exec_status)
        if isinstance(raw_exec_status, str) and raw_exec_status in _VALID_EXECUTION_STATUSES
        else ("executed" if nodes_executed else "plan_only_unexecuted")
    )
    execution_run_id = _parse_optional_uuid(evidence.get("execution_run_id"))
    raw_exec_summary_obj = evidence.get("execution_summary")
    if isinstance(raw_exec_summary_obj, dict):
        # 绝不向前端或只读响应暴露加密脱敏行切片密文
        raw_exec_summary_obj.pop("sanitized_rows_ciphertext", None)
    summary_text_out = row.summary
    auth_redacted = False

    if live_auth_scope_sha256 is not None:
        has_exec_summary = isinstance(raw_exec_summary_obj, dict) and bool(raw_exec_summary_obj)
        stored_exec_auth_sig = (
            raw_exec_summary_obj.get("auth_scope_sha256") if isinstance(raw_exec_summary_obj, dict) else None
        )
        exec_auth_mismatch = (nodes_executed or has_exec_summary) and (
            not allow_execution_read
            or not isinstance(stored_exec_auth_sig, str)
            or stored_exec_auth_sig != live_auth_scope_sha256
        )
        consumed_ev = bool(evidence.get("consumed_execution_evidence", False)) or (
            "consumed_evidence_auth_scope_sha256" in evidence
        )
        stored_consumed_sig = evidence.get("consumed_evidence_auth_scope_sha256")
        consumed_auth_mismatch = consumed_ev and (
            not allow_execution_read
            or not isinstance(stored_consumed_sig, str)
            or stored_consumed_sig != live_auth_scope_sha256
        )
        if exec_auth_mismatch or consumed_auth_mismatch:
            auth_redacted = True
            if exec_auth_mismatch:
                nodes_executed = False
                execution_status = (
                    "skipped_no_execute_permission" if not allow_execution_read else "plan_only_unexecuted"
                )
                execution_run_id = None
                evidence["nodes_executed"] = False
                evidence["execution_status"] = execution_status
                evidence["execution_run_id"] = None
            if isinstance(raw_exec_summary_obj, dict):
                evidence["execution_summary"] = {
                    "run_id": None,
                    "target_node_id": raw_exec_summary_obj.get("target_node_id"),
                    "redacted_reason": "authorization_scope_changed",
                }
                raw_exec_summary_obj = None
            summary_text_out = f"步骤 {int(row.step_no)}（{row.action_kind}）：{_REDACTED_EXECUTION_NOTICE}"
            # 同时隐藏可能经代号还原携带已撤权区域名或均值的决策理由、筛选字面量
            # 与全部执行/模型生成发现（含 scope_summary 与行数）
            evidence.pop("decision_rationale", None)
            evidence.pop("sample_limitation", None)
            evidence.pop("data_scope_kind", None)
            raw_bf = evidence.get("bound_filter")
            if isinstance(raw_bf, dict):
                evidence["bound_filter"] = {
                    **{k: v for k, v in raw_bf.items() if k != "value"},
                    "redacted_reason": "authorization_scope_changed",
                }
            evidence["step_findings"] = [
                p3.AutonomousFindingItem(
                    category="limitation",
                    title=f"步骤 {int(row.step_no)} 实测与推导内容已因授权变更隐藏",
                    detail=_REDACTED_EXECUTION_NOTICE,
                    evidence_node_id=None,
                    confidence="high",
                    execution_verified=False,
                    scope_summary=None,
                ).model_dump(mode="json")
            ]

    raw_exec_summary_text = raw_exec_summary_obj.get("summary_text") if isinstance(raw_exec_summary_obj, dict) else None
    execution_summary = (
        str(raw_exec_summary_text).strip()
        if isinstance(raw_exec_summary_text, str) and raw_exec_summary_text.strip()
        else None
    )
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
    raw_eff_level = evidence.get("effective_model_access_level")
    effective_model_access_level = (
        parse_model_access_level(raw_eff_level) if isinstance(raw_eff_level, str) and raw_eff_level.strip() else None
    )
    raw_scope_kind = evidence.get("data_scope_kind")
    data_scope_kind: ModelDataScopeKind | None = (
        cast(ModelDataScopeKind, raw_scope_kind)
        if isinstance(raw_scope_kind, str) and raw_scope_kind in ("schema_only", "full", "sample", "detail_slice")
        else None
    )
    raw_sample_lim = evidence.get("sample_limitation")
    sample_limitation = (
        str(raw_sample_lim).strip()[:240] if isinstance(raw_sample_lim, str) and raw_sample_lim.strip() else None
    )
    ai_run_id = _parse_optional_uuid(evidence.get("ai_run_id"))
    return (
        p3.AutonomousStepItem(
            id=row.id,
            task_id=row.task_id,
            step_no=int(row.step_no),
            action_kind=row.action_kind,
            status=cast(p3.AutonomousStepStatus, row.status),
            summary=summary_text_out,
            plan_before_json=copy.deepcopy(row.plan_before_json),
            plan_after_json=copy.deepcopy(row.plan_after_json),
            evidence_json=evidence,
            tokens_used=int(row.tokens_used),
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            actual_cost_cny=actual_cost_cny,
            tokens_is_estimated=tokens_is_estimated,
            nodes_executed=nodes_executed,
            execution_status=execution_status,
            execution_run_id=execution_run_id,
            execution_summary=execution_summary,
            decision_source=decision_source,
            model_id=model_id,
            model_name=model_name,
            effective_model_access_level=effective_model_access_level,
            data_scope_kind=data_scope_kind,
            sample_limitation=sample_limitation,
            decision_rationale=decision_rationale,
            ai_run_id=ai_run_id,
            created_at=row.created_at,
        ),
        auth_redacted,
    )


def _parse_findings(raw_items: Sequence[dict[str, Any]]) -> list[p3.AutonomousFindingItem]:
    return [p3.AutonomousFindingItem.model_validate(item) for item in raw_items]


def _redact_plan_filter_literals(
    plan_json: dict[str, Any],
    redacted_node_ids: set[str],
) -> dict[str, Any]:
    """擦除工作副本/步骤快照中由已撤权消费步骤生成的筛选节点字面值（避免数值或 ASCII 筛选阈值泄露）。"""
    cloned = copy.deepcopy(plan_json)
    if not redacted_node_ids or not isinstance(cloned, dict):
        return cloned
    nodes = cloned.get("nodes")
    if not isinstance(nodes, list):
        return cloned
    for node in nodes:
        if not isinstance(node, dict) or node.get("type") != "filter":
            continue
        nid = node.get("id")
        if not isinstance(nid, str) or nid not in redacted_node_ids:
            continue
        cfg = node.get("config")
        if isinstance(cfg, dict) and "value" in cfg:
            cfg.pop("value", None)
            cfg["redacted_reason"] = "authorization_scope_changed"
    return cloned


def _serialize_task(
    row: AnalysisAutonomousTask,
    *,
    steps: Sequence[AnalysisAutonomousStep] = (),
    live_auth_scope_sha256: str | None = None,
    allow_execution_read: bool = True,
) -> p3.AutonomousTaskItem:
    remaining_steps = max(0, int(row.max_steps) - int(row.used_steps))
    remaining_tokens = max(0, int(row.token_budget) - int(row.used_tokens))
    step_pairs = [
        _serialize_step(
            s,
            live_auth_scope_sha256=live_auth_scope_sha256,
            allow_execution_read=allow_execution_read,
        )
        for s in steps
    ]
    any_auth_redacted = any(redacted for _, redacted in step_pairs)
    redacted_filter_node_ids = {
        str(s_item.evidence_json["added_node_id"])
        for s_item, s_redacted in step_pairs
        if s_redacted
        and isinstance(s_item.evidence_json, dict)
        and isinstance(s_item.evidence_json.get("added_node_id"), str)
        and s_item.evidence_json.get("bound_filter") is not None
    }
    if redacted_filter_node_ids:
        serialized_steps = [
            item.model_copy(
                update={
                    "plan_before_json": _redact_plan_filter_literals(item.plan_before_json, redacted_filter_node_ids),
                    "plan_after_json": _redact_plan_filter_literals(item.plan_after_json, redacted_filter_node_ids),
                }
            )
            for item, _ in step_pairs
        ]
        working_plan_out = _redact_plan_filter_literals(row.working_plan_json, redacted_filter_node_ids)
    else:
        serialized_steps = [item for item, _ in step_pairs]
        working_plan_out = copy.deepcopy(row.working_plan_json)
    nodes_executed = any(
        s.nodes_executed and s.status == AnalysisAutonomousStepStatus.COMPLETED.value for s in serialized_steps
    )
    if any_auth_redacted:
        rebuilt_findings: list[p3.AutonomousFindingItem] = []
        for s_item, s_redacted in step_pairs:
            if s_item.status != AnalysisAutonomousStepStatus.COMPLETED.value or s_redacted:
                continue
            raw_sf = s_item.evidence_json.get("step_findings") if isinstance(s_item.evidence_json, dict) else None
            if isinstance(raw_sf, list):
                rebuilt_findings.extend(
                    p3.AutonomousFindingItem.model_validate(entry) for entry in raw_sf if isinstance(entry, dict)
                )
        rebuilt_findings.append(
            p3.AutonomousFindingItem(
                category="limitation",
                title="历史实测结果已因授权变更隐藏",
                detail=_REDACTED_EXECUTION_NOTICE,
                evidence_node_id=None,
                confidence="high",
                execution_verified=False,
                scope_summary=None,
            )
        )
        findings_out = rebuilt_findings
    else:
        findings_out = _parse_findings(row.findings_json or ())
    legacy_step_tokens = sum(int(s.tokens_used) for s in serialized_steps if s.tokens_is_estimated)
    row_actual_cny = Decimal(row.actual_cost_cny or Decimal("0"))
    pure_legacy_without_steps = (
        not serialized_steps and int(row.estimated_cost_micro_usd) > 0 and row_actual_cny <= Decimal("0")
    )
    has_actual_steps = any(not s.tokens_is_estimated for s in serialized_steps)
    has_estimated_steps = any(s.tokens_is_estimated for s in serialized_steps)
    has_actual_usage = (
        has_actual_steps
        or row_actual_cny > Decimal("0")
        or (not pure_legacy_without_steps and int(row.used_tokens) > legacy_step_tokens)
    )
    has_estimated_usage = has_estimated_steps or pure_legacy_without_steps
    tokens_is_estimated = has_estimated_usage and not has_actual_usage
    if tokens_is_estimated:
        actual_cost_cny: str | None = None
    elif has_actual_usage:
        step_actual_cny = sum(
            (_parse_cost_cny(s.actual_cost_cny) or Decimal("0") for s in serialized_steps if not s.tokens_is_estimated),
            Decimal("0"),
        )
        # 优先采用任务账本累计实际费用（覆盖 Phase 2→3 中止无步骤调用）；并与步骤明细取较大值保证一致
        actual_cost_cny = _format_cost_cny(max(row_actual_cny, step_actual_cny))
    else:
        actual_cost_cny = _format_cost_cny(Decimal("0"))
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
        working_plan_json=working_plan_out,
        base_canvas_version=int(row.base_canvas_version),
        branch_anchor_node_id=row.branch_anchor_node_id,
        branch_anchor_port=row.branch_anchor_port,
        source_task_id=row.source_task_id,
        findings=findings_out,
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

    # 先验证画布、所属项目及实际工作副本来源可读性：非项目成员或撤权用户一律返回 404，避免暴露任务存在性。
    canvas_ctx = await _load_autonomous_canvas_context(
        ctx,
        db,
        platform,
        task.canvas_id,
        working_plan_json=task.working_plan_json,
    )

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
        "平均",
        "均值",
        "最大",
        "最高",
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
# 仅在 add_summary 推导 count / distinct_person / sum / max 等口径时放行的专用词
# （#411 / BL-035C：严禁在异常检测/趋势预测中放行，防止上游 avg(revenue) 时问「总额/峰值/排名有没有异常」误绑）。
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
        "总额",
        "合计",
        "总计",
        "峰值",
        "排名",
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
                    f"工作副本基于正式画布第 {canvas_ctx.canvas_version} 版拷贝，"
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
                    f"正式画布仍保持第 {canvas_ctx.canvas_version} 版未改动；"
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
        "drop_empty",
        "split_merge_columns",
        "standardize",
        "window_stats",
        "cohort_retention",
        "hypothesis_test",
        "anova_test",
        "weighted_stats",
        "crosstab_analysis",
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


_NODE_TYPE_DISPLAY_ZH: Final[dict[str, str]] = {
    "dataset": "数据表",
    "excel": "临时表格",
    "filter": "条件筛选",
    "deduplicate": "去重",
    "standardize": "业务标准化",
    "org_match": "经办与部门匹配",
    "aggregate": "分组汇总",
    "post_calc": "计算比值",
    "window_stats": "窗口统计",
    "ts_forecast": "时间序列预测",
    "cohort_retention": "留存队列分析",
    "anomaly_detect": "异常检测",
    "sort": "排序",
    "output": "结果输出",
    "chart": "图表",
    "join": "跨表关联",
    "union": "纵向追加",
    "lookup": "查维",
    "sql": "SQL 节点",
    "python": "Python 节点",
    "formula": "公式节点",
    "subflow": "子流程",
}


def _node_readable_alias(node: Mapping[str, Any], nid: str) -> str:
    raw_label = node.get("label")
    if isinstance(raw_label, str) and raw_label.strip():
        return raw_label.strip()
    ntype = str(node.get("type") or "").strip()
    type_zh = _NODE_TYPE_DISPLAY_ZH.get(ntype)
    if type_zh:
        return f"{type_zh}（{nid}）"
    return nid


@dataclass(frozen=True, slots=True)
class _AutonomousCodebook:
    """服务端本地批准代号本（仅驻留服务端内存，绝不外发真实表头、列名、节点别名或筛选字面值）。"""

    dataset_code_by_source_node_id: dict[str, str]
    dataset_name_by_code: dict[str, str]
    node_id_to_code: dict[str, str]
    node_code_to_id: dict[str, str]
    node_code_to_display: dict[str, str]
    col_name_to_code: dict[str, str]
    col_code_to_name: dict[str, str]
    value_code_to_literal: dict[str, str | int | float | bool]
    actual_data_scope_kind: ModelDataScopeKind = "schema_only"
    sample_limitation: str | None = None
    tier_downgrade_limitation: str | None = None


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
        if code in codebook.node_code_to_display:
            return codebook.node_code_to_display[code]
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
    fresh_execution_steps: Sequence[AnalysisAutonomousStep] | None = None,
    evidence_ceiling: DatasetModelAccessLevel | None = None,
    secret_box: SecretBox | None = None,
    tenant_id: UUID | None = None,
    task_id: UUID | None = None,
) -> tuple[AutonomousEncodedContext, _AutonomousCodebook]:
    """在服务端本地解析字段/目标/筛选语义并构造严格批准代号上下文（零真实列名、表头、别名、摘要或自由文本外发）。"""
    active_ev_ceiling = evidence_ceiling if evidence_ceiling is not None else effective_ceiling
    ceiling_str = active_ev_ceiling.value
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
    node_code_to_display: dict[str, str] = {}
    col_name_to_code: dict[str, str] = {}
    col_code_to_name: dict[str, str] = {}
    value_code_to_literal: dict[str, str | int | float | bool] = {}
    literal_to_value_code: dict[tuple[type, str | int | float | bool], str] = {}

    def _intern_value_code(literal: str | int | float | bool) -> str | None:
        key = (type(literal), literal)
        existing = literal_to_value_code.get(key)
        if existing is not None:
            return existing
        if len(value_code_to_literal) >= 99:
            return None
        vcode = f"V{len(value_code_to_literal) + 1}"
        value_code_to_literal[vcode] = literal
        literal_to_value_code[key] = vcode
        return vcode

    for idx, n in enumerate(nodes, 1):
        if not isinstance(n, dict) or not isinstance(n.get("id"), str):
            continue
        nid = str(n["id"])
        ncode = _next_approved_code("N", idx)
        node_id_to_code[nid] = ncode
        node_code_to_id[ncode] = nid
        node_code_to_display[ncode] = _node_readable_alias(n, nid)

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
            vcode = _intern_value_code(flt_val)
            if vcode is not None:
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

    # 3. 四档按需选档（最小必要原则 + 默认优先汇总 + 严格租户档位集合成员判定，禁止缺口反推与越档外发）
    requested_tier = detect_autonomous_requested_tier(goal, instruction)
    # 严禁将显式空集合 frozenset() 因 falsy 退回全部档位：仅未传入 None 时回退全集
    tenant_allowed: frozenset[DatasetModelAccessLevel] = (
        canvas_ctx.tenant_allowed_levels
        if canvas_ctx.tenant_allowed_levels is not None
        else frozenset(DatasetModelAccessLevel)
    )
    summary_allowed = DatasetModelAccessLevel.SUMMARY in tenant_allowed
    selected_tier = select_allowed_tier_within_ceiling(
        ceiling=active_ev_ceiling,
        requested=requested_tier,
        tenant_allowed_levels=tenant_allowed,
    )

    encoded_execution_evidence: list[AutonomousEncodedExecutionEvidence] = []
    actual_effective_level = DatasetModelAccessLevel.SCHEMA
    actual_scope_kind: ModelDataScopeKind = "schema_only"
    last_slice_limitation: str | None = None
    rows_attached_tier: DatasetModelAccessLevel | None = None

    if selected_tier in (
        DatasetModelAccessLevel.SUMMARY,
        DatasetModelAccessLevel.SAMPLE,
        DatasetModelAccessLevel.DETAIL,
    ):
        evidence_source_steps = completed_steps if fresh_execution_steps is None else fresh_execution_steps
        executed_steps = [
            s
            for s in evidence_source_steps
            if isinstance(s.evidence_json, dict)
            and bool(s.evidence_json.get("nodes_executed", False))
            and isinstance(s.evidence_json.get("execution_summary"), dict)
        ]
        can_send_rows = (
            selected_tier in (DatasetModelAccessLevel.SAMPLE, DatasetModelAccessLevel.DETAIL)
            and not canvas_ctx.person_related
            and not canvas_ctx.has_temp_excel
            and secret_box is not None
            and tenant_id is not None
            and task_id is not None
            and bool(canvas_ctx.auth_scope_sha256)
        )
        for s in executed_steps[-_MAX_EXECUTION_EVIDENCE_STEPS:]:
            ex = cast(dict[str, Any], s.evidence_json["execution_summary"])
            target_nid = ex.get("target_node_id")
            raw_kind = str(ex.get("node_type") or "")
            if (
                not isinstance(target_nid, str)
                or target_nid not in node_id_to_code
                or raw_kind not in _VALID_NODE_KINDS
            ):
                continue
            suppressed = bool(ex.get("suppressed", False))
            schema_only = bool(ex.get("schema_only", False))
            small_groups = _parse_nonneg_int(ex.get("small_groups")) if summary_allowed else 0
            row_count = _parse_nonneg_int(ex.get("output_row_count"))
            raw_delta = ex.get("row_delta")
            row_delta = raw_delta if (summary_allowed and type(raw_delta) is int) else None
            encoded_groups: list[AutonomousEncodedGroupMetric] = []
            ev_scope_kind: Literal["full", "sample", "detail_slice"] = "full"
            ev_sample_limitation: str | None = None
            ev_sample_rows: tuple[dict[str, str | int | float | bool | None], ...] = ()
            if not suppressed and not schema_only:
                # 仅当租户显式开放 summary 档位时才外发分组汇总、统计均值、行数与行差；
                # 若租户为缺口子集（如仅开 schema+detail 未开 summary），严禁混发任何未授权汇总指标！
                if summary_allowed:
                    raw_groups = ex.get("group_rows")
                    if isinstance(raw_groups, list) and raw_groups:
                        for g_row in raw_groups[:_MAX_EXECUTION_EVIDENCE_GROUPS]:
                            if not isinstance(g_row, dict):
                                continue
                            raw_keys = g_row.get("keys")
                            raw_metrics = g_row.get("metrics")
                            if not isinstance(raw_metrics, dict):
                                continue
                            kv_encoded: dict[str, str] = {}
                            key_overflow = False
                            if isinstance(raw_keys, dict):
                                for dim_name, dim_val in raw_keys.items():
                                    if not isinstance(dim_name, str):
                                        continue
                                    fcode = col_name_to_code.get(dim_name)
                                    if fcode is None or not fcode.startswith("F"):
                                        continue
                                    if isinstance(dim_val, (str, int, float, bool)):
                                        vcode = _intern_value_code(dim_val)
                                        if vcode is None:
                                            key_overflow = True
                                            break
                                        kv_encoded[fcode] = vcode
                            if key_overflow:
                                break
                            mv_encoded: dict[str, int | float] = {}
                            for m_name, m_val in raw_metrics.items():
                                if not isinstance(m_name, str) or isinstance(m_val, bool):
                                    continue
                                mcode = col_name_to_code.get(m_name)
                                if mcode is None or not (mcode.startswith("F") or mcode.startswith("M")):
                                    continue
                                if isinstance(m_val, (int, float)) and math.isfinite(float(m_val)):
                                    mv_encoded[mcode] = m_val
                            if mv_encoded:
                                encoded_groups.append(
                                    AutonomousEncodedGroupMetric(key_values=kv_encoded, metrics=mv_encoded)
                                )
                    else:
                        raw_stats = ex.get("metric_stats")
                        if isinstance(raw_stats, dict) and raw_stats and not canvas_ctx.person_related:
                            scalar_metrics: dict[str, int | float] = {}
                            for m_name, stat_obj in raw_stats.items():
                                if not isinstance(m_name, str) or not isinstance(stat_obj, dict):
                                    continue
                                mcode = col_name_to_code.get(m_name)
                                if mcode is None or not (mcode.startswith("F") or mcode.startswith("M")):
                                    continue
                                avg_v = stat_obj.get("avg")
                                if (
                                    isinstance(avg_v, (int, float))
                                    and not isinstance(avg_v, bool)
                                    and math.isfinite(float(avg_v))
                                ):
                                    scalar_metrics[mcode] = avg_v
                            if scalar_metrics:
                                encoded_groups.append(
                                    AutonomousEncodedGroupMetric(key_values={}, metrics=scalar_metrics)
                                )
                # 仅当目标明确需 sample/detail 且加密行切片经实时 auth_scope_sha256 解密通过，二次消毒后附带
                raw_cipher = ex.get("sanitized_rows_ciphertext")
                if (
                    can_send_rows
                    and isinstance(raw_cipher, str)
                    and raw_cipher.strip()
                    and secret_box is not None
                    and tenant_id is not None
                    and task_id is not None
                    and canvas_ctx.auth_scope_sha256 is not None
                ):
                    decrypted = decrypt_autonomous_sample_rows(
                        secret_box,
                        raw_cipher,
                        tenant_id=tenant_id,
                        task_id=task_id,
                        step_no=int(s.step_no),
                        auth_scope_sha256=canvas_ctx.auth_scope_sha256,
                    )
                    if decrypted is not None:
                        dec_rows, dec_total, dec_cols, _ = decrypted
                        slice_tier: Literal["sample", "detail"] = (
                            "detail" if selected_tier is DatasetModelAccessLevel.DETAIL else "sample"
                        )
                        visible_for_slice = [c for c in dec_cols if c not in canvas_ctx.hidden_columns]
                        sliced = build_sanitized_row_slice(
                            rows=dec_rows,
                            col_to_code=col_name_to_code,
                            visible_columns=visible_for_slice,
                            hidden_columns=canvas_ctx.hidden_columns,
                            masked_columns=canvas_ctx.masked_columns,
                            tier=slice_tier,
                            total_rows=max(dec_total, row_count) if summary_allowed else None,
                            max_rows=(
                                AUTONOMOUS_DETAIL_MAX_ROWS if slice_tier == "detail" else AUTONOMOUS_SAMPLE_MAX_ROWS
                            ),
                            max_bytes=DETAIL_MAX_BYTES if slice_tier == "detail" else SAMPLE_MAX_BYTES,
                            person_related=canvas_ctx.person_related,
                            has_temp_excel=canvas_ctx.has_temp_excel,
                            include_total_rows=summary_allowed,
                        )
                        if sliced.rows:
                            ev_scope_kind = sliced.scope_kind
                            ev_sample_limitation = sliced.sample_limitation
                            ev_sample_rows = sliced.rows
                            rows_attached_tier = selected_tier
                            last_slice_limitation = sliced.sample_limitation
            # 未开放 summary 档位时，严禁保留不带合法 sample/detail 行切片的旧步骤（如历史 full 汇总步骤）
            if not summary_allowed and not ev_sample_rows:
                continue
            ev_row_count: int | None = (0 if suppressed else row_count) if summary_allowed else None
            encoded_execution_evidence.append(
                AutonomousEncodedExecutionEvidence(
                    step_no=int(s.step_no),
                    node=node_id_to_code[target_nid],
                    node_kind=cast(NodeKind, raw_kind),
                    row_count=ev_row_count,
                    row_delta=None if (suppressed or not summary_allowed) else row_delta,
                    suppressed=suppressed,
                    small_groups=small_groups,
                    groups=tuple(encoded_groups),
                    scope_kind=ev_scope_kind,
                    sample_limitation=ev_sample_limitation,
                    sample_rows=ev_sample_rows,
                )
            )
        if encoded_execution_evidence:
            if rows_attached_tier is DatasetModelAccessLevel.DETAIL:
                actual_effective_level = DatasetModelAccessLevel.DETAIL
                actual_scope_kind = "detail_slice"
            elif rows_attached_tier is DatasetModelAccessLevel.SAMPLE:
                actual_effective_level = DatasetModelAccessLevel.SAMPLE
                actual_scope_kind = "sample"
            elif summary_allowed:
                actual_effective_level = DatasetModelAccessLevel.SUMMARY
                actual_scope_kind = "full"
            else:
                encoded_execution_evidence.clear()
                actual_effective_level = DatasetModelAccessLevel.SCHEMA
                actual_scope_kind = "schema_only"

    # 基于实际发送档位与行切片事实生成降档/采样局限说明，绝不在已发送样本切片时误报“未外发任何行数据”
    tier_downgrade_limitation: str | None = None
    if level_rank(requested_tier) > level_rank(DatasetModelAccessLevel.SUMMARY) and (
        level_rank(selected_tier) < level_rank(requested_tier) or canvas_ctx.person_related or canvas_ctx.has_temp_excel
    ):
        req_zh = model_access_label_zh(requested_tier)
        if canvas_ctx.person_related:
            cause = "涉人来源禁止升档至样本或明细"
        elif canvas_ctx.has_temp_excel:
            cause = "临时本地表格最高仅允许结构级外发"
        elif requested_tier not in tenant_allowed:
            cause = f"租户未开放「{req_zh}」模型访问档位"
        else:
            cause = f"当前有效模型访问上限为「{model_access_label_zh(selected_tier)}」"
        if rows_attached_tier is DatasetModelAccessLevel.SAMPLE:
            tier_downgrade_limitation = (
                f"本步请求「{req_zh}」诊断，但{cause}，"
                "已按安全边界降档至「样本」档仅发送有界脱敏样本切片（未发送明细级切片）。"
            )
        else:
            actual_zh = model_access_label_zh(actual_effective_level)
            tier_downgrade_limitation = (
                f"本步请求「{req_zh}」诊断，但{cause}，已按安全边界停留在「{actual_zh}」档且未外发任何行数据。"
            )

    if tier_downgrade_limitation and last_slice_limitation:
        step_sample_limitation: str | None = f"{tier_downgrade_limitation}{last_slice_limitation}"[:240]
    elif last_slice_limitation:
        step_sample_limitation = last_slice_limitation
    else:
        step_sample_limitation = tier_downgrade_limitation

    eff_level_str = actual_effective_level.value
    if eff_level_str not in ("schema", "summary", "sample", "detail"):
        eff_level_str = "schema"

    encoded = AutonomousEncodedContext(
        mode=mode,
        requested_action=requested_action,
        requested_source_node=requested_source_code,
        requested_source_port=valid_port,
        ceiling=cast(Any, ceiling_str),
        effective_level=cast(Any, eff_level_str),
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
        execution_evidence=tuple(encoded_execution_evidence),
    )
    codebook = _AutonomousCodebook(
        dataset_code_by_source_node_id=dataset_code_by_source_node_id,
        dataset_name_by_code=dataset_name_by_code,
        node_id_to_code=node_id_to_code,
        node_code_to_id=node_code_to_id,
        node_code_to_display=node_code_to_display,
        col_name_to_code=col_name_to_code,
        col_code_to_name=col_code_to_name,
        value_code_to_literal=value_code_to_literal,
        actual_data_scope_kind=actual_scope_kind,
        sample_limitation=step_sample_limitation,
        tier_downgrade_limitation=tier_downgrade_limitation,
    )
    return encoded, codebook


def _collect_working_plan_referenced_columns(working_plan: Mapping[str, Any]) -> set[str]:
    """收集工作副本全部非源节点引用的业务列名（用于字段撤权/隐藏时的即时阻断校验）。"""
    referenced: set[str] = set()
    nodes = working_plan.get("nodes")
    if not isinstance(nodes, list):
        return referenced
    for node in nodes:
        if not isinstance(node, dict):
            continue
        ntype = str(node.get("type") or "")
        cfg = node.get("config")
        if not isinstance(cfg, dict):
            continue
        if ntype in ("filter", "sort", "split"):
            col = cfg.get("column")
            if isinstance(col, str) and col.strip():
                referenced.add(col.strip())
        elif ntype == "deduplicate":
            for key_name in ("keys", "columns"):
                raw_cols = cfg.get(key_name)
                if isinstance(raw_cols, list):
                    referenced.update(str(c).strip() for c in raw_cols if isinstance(c, str) and c.strip())
            order_by = cfg.get("order_by")
            if isinstance(order_by, str) and order_by.strip():
                referenced.add(order_by.strip())
        elif ntype == "aggregate":
            groups = cfg.get("groups")
            if isinstance(groups, list):
                referenced.update(str(c).strip() for c in groups if isinstance(c, str) and c.strip())
            measures = cfg.get("measures")
            if isinstance(measures, list):
                for m in measures:
                    if isinstance(m, dict) and isinstance(m.get("column"), str) and m["column"].strip():
                        referenced.add(m["column"].strip())
        elif ntype == "window_stats":
            for single_key in ("value_column", "order_by", "column"):
                v = cfg.get(single_key)
                if isinstance(v, str) and v.strip():
                    referenced.add(v.strip())
            part = cfg.get("partition_by")
            if isinstance(part, list):
                referenced.update(str(c).strip() for c in part if isinstance(c, str) and c.strip())
        elif ntype == "ts_forecast":
            for single_key in ("time_column", "value_column"):
                v = cfg.get(single_key)
                if isinstance(v, str) and v.strip():
                    referenced.add(v.strip())
            gb = cfg.get("group_by")
            if isinstance(gb, list):
                referenced.update(str(c).strip() for c in gb if isinstance(c, str) and c.strip())
        elif ntype in ("join", "lookup"):
            for list_key in ("left_on", "right_on", "left_keys", "right_keys", "value_columns"):
                raw_vals = cfg.get(list_key)
                if isinstance(raw_vals, list):
                    referenced.update(str(c).strip() for c in raw_vals if isinstance(c, str) and c.strip())
            for single_key in ("left_key", "right_key"):
                v = cfg.get(single_key)
                if isinstance(v, str) and v.strip():
                    referenced.add(v.strip())
        elif ntype == "select_rename":
            raw_cols = cfg.get("columns")
            if isinstance(raw_cols, list):
                referenced.update(str(c).strip() for c in raw_cols if isinstance(c, str) and c.strip())
            renames = cfg.get("renames")
            if isinstance(renames, dict):
                referenced.update(str(k).strip() for k in renames if isinstance(k, str) and k.strip())
        elif ntype == "chart":
            for single_key in ("axis", "series", "x", "y"):
                v = cfg.get(single_key)
                if isinstance(v, str) and v.strip():
                    referenced.add(v.strip())
            raw_ms = cfg.get("measures")
            if isinstance(raw_ms, list):
                referenced.update(str(c).strip() for c in raw_ms if isinstance(c, str) and c.strip())
        elif ntype == "post_calc":
            for single_key in ("left", "right", "numerator", "denominator", "column"):
                v = cfg.get(single_key)
                if isinstance(v, str) and v.strip():
                    referenced.add(v.strip())
        elif ntype in ("standardize", "org_match"):
            for single_key in ("column", "match_column"):
                v = cfg.get(single_key)
                if isinstance(v, str) and v.strip():
                    referenced.add(v.strip())
    return referenced


def _assert_working_plan_columns_still_authorized(
    working_plan: Mapping[str, Any],
    canvas_ctx: _AutonomousCanvasContext,
) -> None:
    """若工作副本引用的任意业务列已被策略隐藏或撤权，立即 403 阻断（绝不在响应中泄露隐藏列名）。"""
    if not canvas_ctx.hidden_columns:
        return
    referenced = _collect_working_plan_referenced_columns(working_plan)
    if referenced & canvas_ctx.hidden_columns:
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "工作副本依赖的部分字段权限已被收回或隐藏，旧探索任务已失效，请基于当前可见字段重新探索",
            detail={"reason": "working_plan_field_revoked"},
        )


_VALID_ACTIVE_MODEL_TIERS: Final[frozenset[str]] = frozenset(
    {
        DatasetModelAccessLevel.SCHEMA.value,
        DatasetModelAccessLevel.SUMMARY.value,
        DatasetModelAccessLevel.SAMPLE.value,
        DatasetModelAccessLevel.DETAIL.value,
    }
)


def _raise_invalid_step_model_metadata() -> NoReturn:
    raise AppError(
        ErrorCode.PERMISSION_DENIED,
        "任务历史步骤的模型授权元数据缺失或无效，旧探索任务已失效，请重新探索",
        detail={"reason": "model_access_denied", "denied_reason": "invalid_step_model_metadata"},
    )


def _collect_completed_step_model_requirements(
    completed_steps: Sequence[AnalysisAutonomousStep],
) -> dict[UUID, frozenset[DatasetModelAccessLevel]]:
    """收集任务已完成步骤实际使用过的全部模型（含主/备模型）及其逐项曾用档位集合（严禁合并为最高档或对无效元数据降级默认）。"""
    requirements: dict[UUID, set[DatasetModelAccessLevel]] = {}
    for step in completed_steps:
        if not isinstance(step.evidence_json, dict):
            _raise_invalid_step_model_metadata()
        ev = step.evidence_json
        raw_model_id = ev.get("model_id")
        if not isinstance(raw_model_id, str) or not raw_model_id.strip():
            _raise_invalid_step_model_metadata()
        try:
            model_id = UUID(raw_model_id.strip())
        except ValueError:
            _raise_invalid_step_model_metadata()
        raw_level = ev.get("effective_model_access_level")
        if not isinstance(raw_level, str) or raw_level not in _VALID_ACTIVE_MODEL_TIERS:
            _raise_invalid_step_model_metadata()
        step_levels: set[DatasetModelAccessLevel] = {DatasetModelAccessLevel(raw_level)}
        raw_used_levels = ev.get("used_model_access_levels")
        if raw_used_levels is not None:
            if not isinstance(raw_used_levels, list) or not raw_used_levels:
                _raise_invalid_step_model_metadata()
            for item in raw_used_levels:
                if not isinstance(item, str) or item not in _VALID_ACTIVE_MODEL_TIERS:
                    _raise_invalid_step_model_metadata()
                step_levels.add(DatasetModelAccessLevel(item))
        requirements.setdefault(model_id, set()).update(step_levels)
    return {mid: frozenset(levels) for mid, levels in requirements.items()}


async def _assert_used_models_still_authorized(
    platform: AsyncSession,
    *,
    tenant_id: UUID,
    used_model_levels: Mapping[UUID, frozenset[DatasetModelAccessLevel]],
) -> None:
    """核对任务历史步骤实际使用过的全部模型（含备选与换路由前的旧模型）当前仍启用且全部历史曾用档位均未撤权或关闭。"""
    if not used_model_levels:
        return
    grants = read_tenant_model_tier_grants(tenant_id)
    allowed_levels = read_tenant_allowed_model_access_levels(tenant_id)
    rows = (
        await platform.execute(
            sa.select(AiModel, AiProvider)
            .join(AiProvider, AiProvider.provider_code == AiModel.provider_code)
            .where(AiModel.id.in_(list(used_model_levels)))
            .execution_options(populate_existing=True)
        )
    ).all()
    model_map: dict[UUID, tuple[AiModel, AiProvider]] = {model.id: (model, provider) for model, provider in rows}
    for model_id, required_levels in used_model_levels.items():
        if not required_levels:
            _raise_invalid_step_model_metadata()
        pair = model_map.get(model_id)
        if pair is None or not pair[0].enabled or not pair[1].enabled:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "任务历史步骤实际使用的模型或供应商已停用，旧探索任务已失效，请重新探索",
                detail={
                    "reason": "model_access_denied",
                    "denied_reason": "used_model_revoked",
                    "model_id": str(model_id),
                },
            )
        granted_level = grants.get(model_id, DatasetModelAccessLevel.NONE)
        for required_level in sorted(required_levels, key=level_rank):
            if (
                granted_level is DatasetModelAccessLevel.NONE
                or required_level not in allowed_levels
                or not level_allows(granted_level, required_level)
            ):
                raise AppError(
                    ErrorCode.PERMISSION_DENIED,
                    "任务历史步骤实际使用的模型数据访问授权已被收回或降权，已停止任务并禁止绕过切往其他模型",
                    detail={
                        "reason": "model_access_denied",
                        "denied_reason": "used_model_revoked",
                        "model_id": str(model_id),
                        "required_level": required_level.value,
                        "granted_level": granted_level.value,
                    },
                )


def _assert_task_baseline_still_valid_for_resume_or_apply(
    completed_steps: Sequence[AnalysisAutonomousStep],
    canvas_ctx: _AutonomousCanvasContext,
) -> None:
    """恢复暂停任务或应用工作副本前，强制复核历史步骤的授权范围与数据新鲜度基线未失效。"""
    has_executed_step = any(
        isinstance(s.evidence_json, dict) and bool(s.evidence_json.get("nodes_executed", False))
        for s in completed_steps
    )
    if has_executed_step and not canvas_ctx.can_reuse_execution_evidence:
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "当前画布或数据源的执行权限已被收回，旧探索任务无法继续恢复或应用",
            detail={"reason": "autonomous_execute_permission_revoked"},
        )
    for s in completed_steps:
        if not isinstance(s.evidence_json, dict):
            continue
        ev = s.evidence_json
        ex = ev.get("execution_summary") if isinstance(ev.get("execution_summary"), dict) else None
        stored_auth_values = [
            v
            for v in (
                ex.get("auth_scope_sha256") if isinstance(ex, dict) else None,
                ev.get("step_auth_scope_sha256"),
            )
            if isinstance(v, str)
        ]
        if canvas_ctx.auth_scope_sha256 is not None and any(
            v != canvas_ctx.auth_scope_sha256 for v in stored_auth_values
        ):
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "数据权限策略、字段策略或模型访问范围已变更，旧探索工作副本已失效，请重新探索",
                detail={"reason": "autonomous_authorization_changed"},
            )
        stored_fresh_values = [
            v
            for v in (
                ex.get("freshness_sha256") if isinstance(ex, dict) else None,
                ev.get("step_freshness_sha256"),
            )
            if isinstance(v, str)
        ]
        if canvas_ctx.evidence_freshness_sha256 is not None and any(
            v != canvas_ctx.evidence_freshness_sha256 for v in stored_fresh_values
        ):
            raise AppError(
                ErrorCode.OBJECT_VERSION_CONFLICT,
                "上游数据集版本或文件输入批次已升级，旧探索工作副本已过期，请基于最新数据重新探索",
                detail={"reason": "autonomous_source_version_stale"},
            )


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


async def _record_autonomous_preflight_block(
    db: AsyncSession,
    *,
    account_id: UUID,
    employee_id: UUID,
    canvas_id: UUID,
    task_id: UUID | None,
    mode: str,
    source_access_inputs: Sequence[SourceAccessInput],
    error: AppError,
    now: datetime,
    commit: bool = True,
) -> None:
    """记录自主探索或主动洞察在进入模型网关前的预算/档位/权控/过期拦截（零外发、不写入网关计费流水）。"""
    access_scope = (
        "proactive_insight" if mode == AnalysisAutonomousMode.PROACTIVE_INSIGHT.value else "autonomous_explore"
    )
    recheck_res, denied_code = classify_analysis_app_error(error, is_fallback=False)
    run_id = uuid4()
    source_ids = [s.source_id for s in source_access_inputs]
    await record_analysis_model_access(
        db,
        run_id=run_id,
        scene=AiScene.ANALYSIS_CHAT.value,
        access_scope=access_scope,
        canvas_id=canvas_id,
        task_id=task_id,
        conversation_id=None,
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
        "run_id": str(run_id),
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
        "canvas_id": str(canvas_id),
        "access_scope": access_scope,
        "recheck_result": recheck_res,
        "denied_reason": denied_code,
        "dispatched_to_provider": False,
    }
    if task_id is not None:
        detail["task_id"] = str(task_id)
    await write_tenant_audit(
        db,
        action=TenantAuditAction.AI_ANALYSIS_EGRESS,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=account_id,
        actor_employee_id=employee_id,
        target_type="ai_run",
        target_id=run_id,
        outcome=TenantAuditOutcome.DENIED,
        denied_reason=denied_code,
        detail=detail,
    )
    if commit:
        await db.commit()


async def _invoke_autonomous_model_decision(
    *,
    ctx: TenantContext,
    account_id: UUID,
    employee_id: UUID,
    canvas_id: UUID,
    task_id: UUID | None,
    audit_task_id: UUID | None = None,
    ai_run_id: UUID,
    route: ResolvedSceneRoute,
    decision_context: AutonomousEncodedContext,
    source_ids: Sequence[str] = (),
    platform_session_factory: async_sessionmaker[AsyncSession],
    engine_pool: TenantEnginePool | None,
    clock: UtcClock,
    inner_model_builder: InnerModelBuilder | None,
    proven_protected_summary_sources: frozenset[str] = frozenset(),
    working_plan_json: dict[str, Any] | None = None,
    expected_canvas_version: int | None = None,
    expected_evidence_freshness_sha256: str | None = None,
    evidence_earliest_expires_at: datetime | None = None,
    prior_used_model_levels: Mapping[UUID, frozenset[DatasetModelAccessLevel]] | None = None,
) -> AutonomousDecisionResult:
    """在无数据库行锁状态下通过核准模型网关（GatewayModel）执行一次自主探索决策与每次发送前实时重验（含重试与主备切换）。"""
    requires_execution_evidence = bool(decision_context.execution_evidence)
    has_detail_rows = any(
        ev.scope_kind == "detail_slice" and ev.sample_rows for ev in decision_context.execution_evidence
    )
    has_sample_rows = any(ev.scope_kind == "sample" and ev.sample_rows for ev in decision_context.execution_evidence)
    has_summary_evidence = any(
        ev.scope_kind == "full" or bool(ev.groups) or ev.row_count is not None or ev.row_delta is not None
        for ev in decision_context.execution_evidence
    )
    required_purpose: ModelAccessPurpose
    required_tier: DatasetModelAccessLevel
    if has_detail_rows:
        required_purpose = "detail_analysis"
        required_tier = DatasetModelAccessLevel.DETAIL
    elif has_sample_rows:
        required_purpose = "sample_inspect"
        required_tier = DatasetModelAccessLevel.SAMPLE
    elif requires_execution_evidence:
        required_purpose = "summary_qa"
        required_tier = DatasetModelAccessLevel.SUMMARY
    else:
        required_purpose = "structure_proposal"
        required_tier = DatasetModelAccessLevel.SCHEMA

    def _verify_live_send_freshness(live_canvas_ctx: _AutonomousCanvasContext, live_now: datetime) -> None:
        if expected_canvas_version is not None:
            _assert_task_canvas_version_current(
                live_canvas_version=live_canvas_ctx.canvas_version,
                base_canvas_version=expected_canvas_version,
            )
        if requires_execution_evidence and (
            not live_canvas_ctx.can_reuse_execution_evidence
            or not expected_evidence_freshness_sha256
            or live_canvas_ctx.evidence_freshness_sha256 != expected_evidence_freshness_sha256
            or evidence_earliest_expires_at is None
            or live_now > evidence_earliest_expires_at
        ):
            raise AppError(
                ErrorCode.OBJECT_VERSION_CONFLICT,
                "中间实测结果已因数据授权范围、数据集版本或时效变更失效，已拦截本次模型外发请求，请重试",
                detail={"reason": "execution_context_stale"},
            )

    async def _recheck() -> None:
        live_now = read_clock(clock)
        async with (
            platform_session_factory() as ps,
            open_tenant_session(
                ctx.tenant_id,
                platform_session=ps,
                engine_pool=engine_pool,
                now=live_now,
            ) as ts,
        ):
            await verify_live_tenant_session(ctx, ps, now=live_now)
            await ensure_tenant_config_loaded(ctx.tenant_id, tenant_session=ts, platform_session=ps)
            if prior_used_model_levels:
                await _assert_used_models_still_authorized(
                    ps,
                    tenant_id=ctx.tenant_id,
                    used_model_levels=prior_used_model_levels,
                )
            current = await refresh_tenant_grants(ctx, ts, platform_session=ps, now=live_now)
            live_canvas_ctx = await _load_autonomous_canvas_context(
                current,
                ts,
                ps,
                canvas_id,
                proven_protected_summary_sources=proven_protected_summary_sources,
                working_plan_json=working_plan_json,
            )
            _verify_live_send_freshness(live_canvas_ctx, live_now)
            if working_plan_json is not None:
                _assert_working_plan_columns_still_authorized(working_plan_json, live_canvas_ctx)
            if task_id is not None:
                live_task = await ts.get(AnalysisAutonomousTask, task_id)
                if live_task is None or live_task.status != AnalysisAutonomousStatus.RUNNING.value:
                    raise AppError(
                        ErrorCode.OBJECT_VERSION_CONFLICT,
                        "自主探索任务状态已变更，已停止发送模型请求",
                        detail={"reason": "task_state_changed"},
                    )
                _assert_task_canvas_version_current(
                    live_canvas_version=live_canvas_ctx.canvas_version,
                    base_canvas_version=int(live_task.base_canvas_version),
                )

    async def _authorize_target(
        model_id: UUID,
        model_name: str,
        provider_code: str,
        is_backup: bool,
    ) -> tuple[str, UUID]:
        live_now = read_clock(clock)
        async with (
            platform_session_factory() as ps,
            open_tenant_session(
                ctx.tenant_id,
                platform_session=ps,
                engine_pool=engine_pool,
                now=live_now,
            ) as ts,
        ):
            await verify_live_tenant_session(ctx, ps, now=live_now)
            target_row = (
                await ps.execute(
                    sa.select(AiModel, AiProvider)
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
            current = await refresh_tenant_grants(ctx, ts, platform_session=ps, now=live_now)
            live_canvas_ctx = await _load_autonomous_canvas_context(
                current,
                ts,
                ps,
                canvas_id,
                proven_protected_summary_sources=proven_protected_summary_sources,
                working_plan_json=working_plan_json,
            )
            _verify_live_send_freshness(live_canvas_ctx, live_now)
            if working_plan_json is not None:
                _assert_working_plan_columns_still_authorized(working_plan_json, live_canvas_ctx)
            live_sources = live_canvas_ctx.source_access_inputs
        if has_summary_evidence and required_tier is not DatasetModelAccessLevel.SUMMARY:
            ensure_model_target_authorized(
                model_id=model_id,
                model_name=model_name,
                provider_code=provider_code,
                is_backup=is_backup,
                tenant_id=ctx.tenant_id,
                sources=live_sources,
                purpose="summary_qa",
                requested_level=DatasetModelAccessLevel.SUMMARY,
            )
        decision = ensure_model_target_authorized(
            model_id=model_id,
            model_name=model_name,
            provider_code=provider_code,
            is_backup=is_backup,
            tenant_id=ctx.tenant_id,
            sources=live_sources,
            purpose=required_purpose,
            requested_level=required_tier,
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
        canvas_id=canvas_id,
        task_id=audit_task_id if audit_task_id is not None else task_id,
        access_scope=("proactive_insight" if decision_context.mode == "proactive_insight" else "autonomous_explore"),
        source_ids=source_ids,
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
    existing_param_names: set[str] | None = None,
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
                        f"正式画布仍保持第 {canvas_ctx.canvas_version} 版未改动。）"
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
        needs_runtime_param = isinstance(filter_value, str) or (
            isinstance(filter_value, (int, float))
            and not isinstance(filter_value, bool)
            and abs(float(filter_value)) >= 1_000_000_000
        )
        param_name: str | None = None
        param_kind: Literal["dimension", "number"] | None = None
        if needs_runtime_param:
            taken_params = set(existing_param_names or ())
            param_name = _next_unique_key(taken_params, "auto_param", step_no)
            param_kind = "dimension" if isinstance(filter_value, str) else "number"
            flt_config: dict[str, Any] = {
                "column": col,
                "op": decision.filter_op,
                "parameter": param_name,
            }
            bound_filter_ev: dict[str, Any] = {
                "column": col,
                "op": decision.filter_op,
                "value": filter_value,
                "parameter": param_name,
                "parameter_kind": param_kind,
            }
        else:
            flt_config = {
                "column": col,
                "op": decision.filter_op,
                "value": filter_value,
            }
            bound_filter_ev = {
                "column": col,
                "op": decision.filter_op,
                "value": filter_value,
            }

        flt_node: dict[str, Any] = {
            "id": added_node_id,
            "type": "filter",
            "label": f"自主筛选：{col}",
            "config_version": 1,
            "config": flt_config,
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
                "bound_filter": bound_filter_ev,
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
        if instruction and instruction.strip():
            anom_ignored = [
                *[spec.source_name for spec in canvas_ctx.source_nodes if spec.source_name],
                *[str(n["id"]) for n in nodes if isinstance(n, dict) and isinstance(n.get("id"), str)],
            ]
            unmatched_anom_terms = _extract_unmatched_chinese_terms(
                instruction,
                action_kind="add_anomaly_check",
                known_columns=list(dict.fromkeys([*dims, *measures, *canvas_ctx.dimensions, *canvas_ctx.measures])),
                ignored_phrases=anom_ignored,
                already_unknown=[],
            )
            if unmatched_anom_terms:
                hint = _format_available_columns_hint(dims, measures)
                _raise_field_clarification(
                    f"步骤指令包含未精确匹配到可见列名的业务词「{'、'.join(unmatched_anom_terms)}」，请明确指定列名（{hint}）",
                    available_dimensions=dims,
                    available_measures=measures,
                    unmatched_terms=unmatched_anom_terms,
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
        if instruction and instruction.strip():
            fcst_ignored = [
                *[spec.source_name for spec in canvas_ctx.source_nodes if spec.source_name],
                *[str(n["id"]) for n in nodes if isinstance(n, dict) and isinstance(n.get("id"), str)],
            ]
            unmatched_fcst_terms = _extract_unmatched_chinese_terms(
                instruction,
                action_kind="add_forecast",
                known_columns=list(dict.fromkeys([*dims, *measures, *canvas_ctx.dimensions, *canvas_ctx.measures])),
                ignored_phrases=fcst_ignored,
                already_unknown=[],
            )
            if unmatched_fcst_terms:
                hint = _format_available_columns_hint(dims, measures)
                _raise_field_clarification(
                    f"步骤指令包含未精确匹配到可见列名的业务词「{'、'.join(unmatched_fcst_terms)}」，请明确指定列名（{hint}）",
                    available_dimensions=dims,
                    available_measures=measures,
                    unmatched_terms=unmatched_fcst_terms,
                    source_node_id=parent_id,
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


@dataclass(frozen=True, slots=True)
class _WorkingPlanExecutionOutcome:
    """工作副本目标节点经既有隔离分析引擎实测后的受控结果摘要（绝不含未保护明细行）。"""

    executed: bool
    status: p3.AutonomousStepExecutionStatus
    run_id: UUID | None = None
    target_node_id: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    summary_dict: dict[str, Any] | None = None
    statistical_findings: tuple[p3.AutonomousFindingItem, ...] = ()
    limitation_findings: tuple[p3.AutonomousFindingItem, ...] = ()


_PROTECTED_SUMMARY_NODE_TYPES: Final[frozenset[str]] = frozenset({"aggregate", "window_stats", "ts_forecast"})


def _proven_protected_summary_source_ids(
    completed_steps: Sequence[AnalysisAutonomousStep],
    working_plan: Mapping[str, Any] | None,
) -> frozenset[str]:
    """仅返回经真实执行（非 schema_only）且在工作副本血缘上确经保护汇总节点产出的 `dataset:<uuid>` 集合（BL-041）。

    严禁仅凭裸 `output` 节点或画布上任意步骤已执行，就将不相关分支或未汇总涉人来源整体标记为已受保护汇总。
    """
    if not isinstance(working_plan, Mapping):
        return frozenset()
    raw_nodes = working_plan.get("nodes")
    raw_edges = working_plan.get("edges")
    if not isinstance(raw_nodes, list) or not isinstance(raw_edges, list):
        return frozenset()
    node_by_id: dict[str, Mapping[str, Any]] = {
        str(n["id"]): n for n in raw_nodes if isinstance(n, Mapping) and isinstance(n.get("id"), str)
    }
    parents_by_target: dict[str, list[str]] = {}
    for edge in raw_edges:
        if isinstance(edge, Mapping) and isinstance(edge.get("source"), str) and isinstance(edge.get("target"), str):
            parents_by_target.setdefault(str(edge["target"]), []).append(str(edge["source"]))

    def _ancestor_datasets(start_node_id: str) -> set[str]:
        visited: set[str] = set()
        stack: list[str] = [start_node_id]
        ds_ids: set[str] = set()
        while stack:
            cur = stack.pop()
            if cur in visited:
                continue
            visited.add(cur)
            node = node_by_id.get(cur)
            if node is not None and node.get("type") == "dataset":
                cfg = node.get("config")
                raw_ds = cfg.get("dataset_id") if isinstance(cfg, Mapping) else None
                if isinstance(raw_ds, str) and raw_ds:
                    ds_ids.add(f"dataset:{raw_ds}")
            stack.extend(p_id for p_id in parents_by_target.get(cur, ()) if p_id not in visited)
        return ds_ids

    proven: set[str] = set()
    for step in completed_steps:
        ev = step.evidence_json if isinstance(step.evidence_json, dict) else None
        if not ev or not bool(ev.get("nodes_executed", False)):
            continue
        ex = ev.get("execution_summary")
        if not isinstance(ex, dict) or bool(ex.get("schema_only", False)):
            continue
        node_type = ex.get("node_type")
        target_nid = ex.get("node_id") if isinstance(ex.get("node_id"), str) else None
        if target_nid is None:
            continue
        if node_type in _PROTECTED_SUMMARY_NODE_TYPES:
            proven.update(_ancestor_datasets(target_nid))
        elif node_type == "output":
            # 仅当 output 的直接/间接祖先链上确实经过保护汇总节点时，才认可该汇总节点对应的来源数据集。
            stack_out = list(parents_by_target.get(target_nid, ()))
            seen_out: set[str] = set()
            while stack_out:
                cur = stack_out.pop()
                if cur in seen_out:
                    continue
                seen_out.add(cur)
                p_node = node_by_id.get(cur)
                if p_node is not None and p_node.get("type") in _PROTECTED_SUMMARY_NODE_TYPES:
                    proven.update(_ancestor_datasets(cur))
                    continue
                stack_out.extend(gp for gp in parents_by_target.get(cur, ()) if gp not in seen_out)
    return frozenset(proven)


def _with_protected_summary_sources(
    sources: Sequence[SourceAccessInput],
    *,
    proven_source_ids: frozenset[str],
) -> tuple[SourceAccessInput, ...]:
    if not proven_source_ids:
        return tuple(sources)
    return tuple(
        replace(src, protected_summary_available=True)
        if (src.source_kind != "excel" and src.source_id in proven_source_ids)
        else src
        for src in sources
    )


def _collect_working_plan_parameters(
    raw_canvas_parameters: Sequence[dict[str, Any]],
    completed_step_evidences: Sequence[dict[str, Any]],
    *,
    current_evidence: dict[str, Any] | None = None,
) -> tuple[list[Parameter], dict[str, str | int | float | bool]]:
    """汇总正式画布声明参数与当前有效工作副本步骤绑定的运行时筛选参数（文本筛选严格走参数化契约）。"""
    declared_by_name: dict[str, Parameter] = {}
    for raw_p in raw_canvas_parameters:
        param = Parameter.model_validate(raw_p)
        declared_by_name[param.name] = param

    run_values: dict[str, str | int | float | bool] = {}
    all_evidences: list[dict[str, Any]] = [*completed_step_evidences]
    if current_evidence is not None:
        all_evidences.append(current_evidence)

    for ev in all_evidences:
        bf = ev.get("bound_filter")
        if not isinstance(bf, dict):
            continue
        pname = bf.get("parameter")
        pkind = bf.get("parameter_kind")
        pval = bf.get("value")
        if (
            isinstance(pname, str)
            and pname
            and pkind in ("dimension", "number", "department")
            and isinstance(pval, (str, int, float, bool))
        ):
            if pname not in declared_by_name:
                declared_by_name[pname] = Parameter(name=pname, kind=pkind)
            run_values[pname] = pval

    return list(declared_by_name.values()), run_values


def _format_exec_number(value: int | float) -> str:
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    num = float(value)
    if not math.isfinite(num):
        return "—"
    if num.is_integer():
        return str(int(num))
    return f"{num:.4f}".rstrip("0").rstrip(".")


def _build_execution_summary_and_findings(
    *,
    run_id: UUID,
    target_node_id: str,
    node_type: str,
    nr: dto.NodeResult,
    is_grouped_summary_output: bool,
    person_related: bool,
    auth_scope_sha256: str,
    freshness_sha256: str,
    freshness_expires_at: datetime,
    has_temp_excel: bool = False,
    hidden_columns: frozenset[str] = frozenset(),
    masked_columns: frozenset[str] = frozenset(),
    box: SecretBox | None = None,
    tenant_id: UUID | None = None,
    task_id: UUID | None = None,
    step_no: int = 1,
    graph: PlanGraph | None = None,
    target_node_obj: Node | None = None,
    plan_digest: str | None = None,
    canvas_version: int | None = None,
    source_refs: Mapping[UUID, dto.SourceVersionRef] | None = None,
    live_rule_versions: Mapping[UUID, int] | None = None,
) -> _WorkingPlanExecutionOutcome:
    """从隔离引擎产出的 NodeResult 提取受控、脱敏执行摘要与可追溯统计发现（绝不泄露被抑制分组或涉人明细）。"""
    freshness_meta: dict[str, Any] = {
        "auth_scope_sha256": auth_scope_sha256,
        "freshness_sha256": freshness_sha256,
        "freshness_expires_at": freshness_expires_at.isoformat(),
    }
    if plan_digest is not None:
        freshness_meta["plan_digest"] = plan_digest
    node_ev = nr.node_evidence
    input_counts = dict(node_ev.input_row_counts) if node_ev is not None else {}
    output_row_count = (
        int(node_ev.output_row_count)
        if node_ev is not None
        else (int(nr.row_count) if nr.row_count is not None else len(nr.rows))
    )
    row_delta = node_ev.row_delta if node_ev is not None else None
    source_desc_parts = [
        f"{ref.name} v{ref.version}" if ref.version is not None else ref.name
        for ref in (node_ev.source_versions if node_ev is not None else ())
    ]
    source_desc = "、".join(source_desc_parts) if source_desc_parts else "已授权来源"
    in_total = sum(input_counts.values()) if input_counts else None
    flow_desc = (
        f"输入 {in_total} 行 -> 输出 {output_row_count} 行" if in_total is not None else f"输出 {output_row_count} 行"
    )
    scope_summary = f"节点 {target_node_id}（{node_type}） · 隔离进程实测 · {flow_desc} · 来源：{source_desc}"[:240]

    calc_evidence = None
    if graph is not None and target_node_obj is not None and plan_digest is not None:
        calc_numerator: str | None = None
        calc_denominator: str | None = None
        calc_unit: str | None = None
        if isinstance(target_node_obj, RatioNode):
            calc_numerator = target_node_obj.config.numerator
            calc_denominator = target_node_obj.config.denominator
        elif isinstance(target_node_obj, AggregateNode) and len(target_node_obj.config.measures) == 1:
            op = target_node_obj.config.measures[0].op
            calc_unit = "人" if op == "distinct_person" else ("条" if op == "count" else None)
        calc_scope_kind: Literal["full", "sample", "detail_slice"] = (
            "sample"
            if (node_ev is not None and (node_ev.is_sample or node_ev.execution_mode == "sample_preview"))
            else "full"
        )
        calc_limitation = node_ev.sample_limitation if node_ev is not None else None
        calc_evidence = build_calculation_evidence_ref(
            run_id=run_id,
            graph=graph,
            node=target_node_obj,
            port=nr.port,
            plan_digest=plan_digest,
            canvas_version=canvas_version,
            source_versions=node_ev.source_versions if node_ev is not None else (),
            source_refs=source_refs or {},
            live_rule_versions=live_rule_versions,
            scope_kind=calc_scope_kind,
            sample_limitation=calc_limitation,
            suppressed=bool(nr.suppressed),
            small_groups=int(nr.small_groups),
            min_group_size=int(nr.min_group_size),
            numerator=calc_numerator,
            denominator=calc_denominator,
            unit=calc_unit,
        )

    # 1. 纯结构输出（如未汇总涉人节点）绝不产出数值统计发现
    if nr.schema_only:
        summary_text = f"节点 {target_node_id} 仅返回受保护列结构（未输出业务明细数值）。"
        summary_dict: dict[str, Any] = {
            **freshness_meta,
            "run_id": str(run_id),
            "target_node_id": target_node_id,
            "node_type": node_type,
            "input_row_counts": {},
            "output_row_count": 0,
            "row_delta": None,
            "suppressed": bool(nr.suppressed),
            "small_groups": int(nr.small_groups),
            "min_group_size": int(nr.min_group_size),
            "truncated": False,
            "schema_only": True,
            "group_rows": [],
            "metric_stats": {},
            "summary_text": summary_text,
            "scope_summary": scope_summary,
        }
        return _WorkingPlanExecutionOutcome(
            executed=True,
            status="executed",
            run_id=run_id,
            target_node_id=target_node_id,
            summary_dict=summary_dict,
            statistical_findings=(),
            limitation_findings=(
                p3.AutonomousFindingItem(
                    category="limitation",
                    title="涉人保护约束：当前节点仅返回受保护列结构",
                    detail=summary_text,
                    evidence_node_id=target_node_id,
                    evidence_port=nr.port,
                    evidence_run_id=run_id,
                    confidence="high",
                    execution_verified=True,
                    scope_summary=scope_summary,
                    calculation_evidence=calc_evidence,
                ),
            ),
        )

    # 2. 触发涉人小样本全局抑制：严禁输出任何被抑制分组名或数值，不产出 statistical_finding
    if nr.suppressed:
        summary_text = (
            f"涉人小样本保护已触发（最小分组阈值 {nr.min_group_size} 人，共抑制 {nr.small_groups} 个小样本分组），"
            "结果已按「—」抑制隐藏，不展示或外发任何被抑制分组数值。"
        )
        summary_dict = {
            **freshness_meta,
            "run_id": str(run_id),
            "target_node_id": target_node_id,
            "node_type": node_type,
            "input_row_counts": {},
            "output_row_count": 0,
            "row_delta": None,
            "suppressed": True,
            "small_groups": int(nr.small_groups),
            "min_group_size": int(nr.min_group_size),
            "truncated": False,
            "schema_only": False,
            "group_rows": [],
            "metric_stats": {},
            "summary_text": summary_text,
            "scope_summary": scope_summary,
        }
        return _WorkingPlanExecutionOutcome(
            executed=True,
            status="executed",
            run_id=run_id,
            target_node_id=target_node_id,
            summary_dict=summary_dict,
            statistical_findings=(),
            limitation_findings=(
                p3.AutonomousFindingItem(
                    category="limitation",
                    title="涉人小样本保护已抑制结果展示",
                    detail=summary_text,
                    evidence_node_id=target_node_id,
                    evidence_port=nr.port,
                    evidence_run_id=run_id,
                    confidence="high",
                    execution_verified=True,
                    scope_summary=scope_summary,
                    calculation_evidence=calc_evidence,
                ),
            ),
        )

    # 3. 隔离引擎实测成功且未全局抑制：提取分组汇总行（仅限汇总/统计类输出）或标量指标统计（行级算子）
    dim_set = set(nr.dimensions)
    metric_cols = [c for c in nr.columns if c not in dim_set]
    group_rows: list[dict[str, Any]] = []
    metric_stats: dict[str, dict[str, int | float]] = {}

    if is_grouped_summary_output:
        for row in nr.rows[:_MAX_EXECUTION_EVIDENCE_GROUPS]:
            keys_entry: dict[str, str | int | float | bool] = {}
            for dcol in nr.dimensions:
                val = row.get(dcol)
                if isinstance(val, (str, int, float, bool)):
                    keys_entry[dcol] = val
            metrics_entry: dict[str, int | float] = {}
            for mcol in metric_cols:
                val = row.get(mcol)
                if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)):
                    metrics_entry[mcol] = val
            if metrics_entry:
                group_rows.append({"keys": keys_entry, "metrics": metrics_entry})
    elif not person_related:
        for mcol in metric_cols:
            vals: list[float] = []
            for row in nr.rows:
                raw_v = row.get(mcol)
                if isinstance(raw_v, (int, float)) and not isinstance(raw_v, bool):
                    num_v = float(raw_v)
                    if math.isfinite(num_v):
                        vals.append(num_v)
            if vals:
                metric_stats[mcol] = {
                    "min": round(min(vals), 6),
                    "max": round(max(vals), 6),
                    "avg": round(sum(vals) / len(vals), 6),
                }

    # 构造简明可读的指标摘要与经执行验证的 statistical_finding（全部数值均严格来源于本次隔离执行结果）
    stat_parts: list[str] = []
    if group_rows:
        preview_items: list[str] = []
        for g in group_rows[:6]:
            key_label = " / ".join(str(v) for v in g["keys"].values()) if g["keys"] else "全局"
            m_label = "、".join(f"{k}={_format_exec_number(v)}" for k, v in g["metrics"].items())
            preview_items.append(f"{key_label}：{m_label}")
        extra_groups_note = f"（共 {len(nr.rows)} 组，摘录前 {len(preview_items)} 组）" if len(nr.rows) > 6 else ""
        stat_parts.append(f"共 {len(nr.rows)} 组实测结果{extra_groups_note}：" + "；".join(preview_items))
    else:
        delta_desc = f"（变化 {row_delta:+d} 行）" if row_delta is not None else ""
        stat_parts.append(f"{flow_desc}{delta_desc}")
        if metric_stats:
            ms_items = [
                (
                    f"{col} 均值 {_format_exec_number(st['avg'])}"
                    f"（{_format_exec_number(st['min'])}~{_format_exec_number(st['max'])}）"
                )
                for col, st in list(metric_stats.items())[:3]
            ]
            stat_parts.append("；".join(ms_items))

    if nr.small_groups > 0:
        stat_parts.append(f"另有 {nr.small_groups} 个小样本分组（<{nr.min_group_size} 人）已按保护规则抑制")

    summary_text = "；".join(stat_parts)[:360]
    sanitized_rows_ciphertext: str | None = None
    if (
        not is_grouped_summary_output
        and not person_related
        and not has_temp_excel
        and nr.rows
        and box is not None
        and tenant_id is not None
        and task_id is not None
    ):
        visible_cols = [c for c in nr.columns if c not in hidden_columns]
        if visible_cols:
            col_roles: dict[str, Literal["dimension", "measure"]] = {
                c: ("dimension" if c in dim_set else "measure") for c in visible_cols
            }
            cleaned_rows, byte_trunc = sanitize_rows_for_sealed_storage(
                rows=nr.rows,
                visible_columns=visible_cols,
                hidden_columns=hidden_columns,
                masked_columns=masked_columns,
                max_rows=AUTONOMOUS_DETAIL_MAX_ROWS,
                max_bytes=DETAIL_MAX_BYTES,
            )
            if cleaned_rows:
                sanitized_rows_ciphertext = encrypt_autonomous_sample_rows(
                    box,
                    tenant_id=tenant_id,
                    task_id=task_id,
                    step_no=step_no,
                    auth_scope_sha256=auth_scope_sha256,
                    rows=cleaned_rows,
                    total_rows=output_row_count,
                    columns=col_roles,
                    byte_truncated=byte_trunc,
                )
    summary_dict = {
        **freshness_meta,
        "run_id": str(run_id),
        "target_node_id": target_node_id,
        "node_type": node_type,
        "input_row_counts": {} if person_related else input_counts,
        "output_row_count": output_row_count,
        "row_delta": None if person_related else row_delta,
        "suppressed": False,
        "small_groups": int(nr.small_groups),
        "min_group_size": int(nr.min_group_size),
        "truncated": bool(nr.truncated),
        "schema_only": False,
        "group_rows": group_rows,
        "metric_stats": metric_stats,
        "summary_text": summary_text,
        "scope_summary": scope_summary,
        **({"sanitized_rows_ciphertext": sanitized_rows_ciphertext} if sanitized_rows_ciphertext else {}),
    }

    stat_finding = p3.AutonomousFindingItem(
        category="statistical_finding",
        title=f"节点 {target_node_id} 隔离执行实测结果",
        detail=f"经隔离分析引擎实测（运行 {run_id}，{scope_summary}）：{summary_text}"[:1000],
        evidence_node_id=target_node_id,
        evidence_port=nr.port,
        evidence_run_id=run_id,
        confidence="high",
        execution_verified=True,
        scope_summary=scope_summary,
        calculation_evidence=calc_evidence,
    )
    extra_limitations: list[p3.AutonomousFindingItem] = []
    if nr.truncated:
        extra_limitations.append(
            p3.AutonomousFindingItem(
                category="limitation",
                title="结果展示行数截断说明",
                detail=f"节点 {target_node_id} 实际输出 {output_row_count} 行，中间摘要按受控上限截取前部代表分组。",
                evidence_node_id=target_node_id,
                evidence_port=nr.port,
                evidence_run_id=run_id,
                confidence="high",
                execution_verified=True,
                scope_summary=scope_summary,
                calculation_evidence=calc_evidence,
            )
        )
    if nr.small_groups > 0:
        extra_limitations.append(
            p3.AutonomousFindingItem(
                category="limitation",
                title="涉人小样本分组保护说明",
                detail=(
                    f"节点 {target_node_id} 有 {nr.small_groups} 个小样本分组（<{nr.min_group_size} 人）"
                    "已按保护规则抑制，不纳入外发与展示。"
                ),
                evidence_node_id=target_node_id,
                evidence_port=nr.port,
                evidence_run_id=run_id,
                confidence="high",
                execution_verified=True,
                scope_summary=scope_summary,
                calculation_evidence=calc_evidence,
            )
        )
    return _WorkingPlanExecutionOutcome(
        executed=True,
        status="executed",
        run_id=run_id,
        target_node_id=target_node_id,
        summary_dict=summary_dict,
        statistical_findings=(stat_finding,),
        limitation_findings=tuple(extra_limitations),
    )


async def _execute_working_plan_node_isolated(
    *,
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    canvas_id: UUID,
    canvas_version: int,
    project_id: UUID | None,
    plan_dict: dict[str, Any],
    stored_canvas_plan: Plan,
    stored_confirmations: dict[str, Any],
    declared_parameters: list[Parameter],
    run_parameter_values: dict[str, str | int | float | bool],
    target_node_id: str,
    person_related: bool,
    box: SecretBox,
    settings: Settings,
    clock: UtcClock,
    task_id: UUID | None = None,
    step_no: int = 1,
    has_temp_excel: bool = False,
    hidden_columns: frozenset[str] = frozenset(),
    masked_columns: frozenset[str] = frozenset(),
) -> _WorkingPlanExecutionOutcome:
    """复用既有 RunTracker、授权读数与独立隔离分析进程执行工作副本目标节点（零临时文件落盘、零权限降级）。"""
    plan = Plan.model_validate(plan_dict)
    graph = PlanGraph(plan, target_node_id)
    if graph.issues:
        return _WorkingPlanExecutionOutcome(
            executed=False,
            status="failed",
            target_node_id=target_node_id,
            error_code=ErrorCode.VALIDATION_FAILED.value,
            error_message="工作副本节点图结构校验未通过，未执行隔离计算",
            limitation_findings=(
                p3.AutonomousFindingItem(
                    category="limitation",
                    title="工作副本节点未执行说明",
                    detail="当前工作副本节点拓扑存在未就绪配置，隔离执行未触发；本步未产出已验证统计发现。",
                    evidence_node_id=target_node_id,
                    confidence="high",
                    execution_verified=False,
                ),
            ),
        )

    # 反例 3（临时文件零落盘红线）：目标分支依赖未持久化的临时 ExcelNode 且无运行时上传输入时，
    # 严禁落盘或伪造后台持久读取，直接诚实标注未执行局限。
    if any(isinstance(node, ExcelNode) for node in graph.order):
        return _WorkingPlanExecutionOutcome(
            executed=False,
            status="skipped_temp_excel_no_runtime_input",
            target_node_id=target_node_id,
            limitation_findings=(
                p3.AutonomousFindingItem(
                    category="limitation",
                    title="临时本地表格未执行说明（零落盘约束）",
                    detail=(
                        f"节点 {target_node_id} 上游包含未持久化的临时本地表格节点；系统严格遵循临时文件零落盘红线，"
                        "绝不将其写入磁盘或伪造后台持久读取。请应用到个人草稿并在画布中提供运行时本地表格后执行计算。"
                    ),
                    evidence_node_id=target_node_id,
                    confidence="high",
                    execution_verified=False,
                ),
            ),
        )

    if not has_permission(ctx, ANALYSIS_CANVAS_EXECUTE):
        return _WorkingPlanExecutionOutcome(
            executed=False,
            status="skipped_no_execute_permission",
            target_node_id=target_node_id,
            limitation_findings=(
                p3.AutonomousFindingItem(
                    category="limitation",
                    title="缺少画布执行权限（当前仅配置未执行）",
                    detail="当前账号不具备画布执行权限，已按最小权限原则仅保存工作副本配置而未触发隔离计算。",
                    evidence_node_id=target_node_id,
                    confidence="high",
                    execution_verified=False,
                ),
            ),
        )

    # 安全门禁：禁止自主探索工作副本执行任何未确认的 Python/SQL 代码节点
    stored_by_id = {n.id: n for n in stored_canvas_plan.nodes}
    for node in graph.order:
        if isinstance(node, PythonNode | SqlNode) or (isinstance(node, SubflowNode) and _subflow_has_code_node(node)):
            orig = stored_by_id.get(node.id)
            if orig is None or orig != node or (isinstance(node, PythonNode) and node.id not in stored_confirmations):
                return _WorkingPlanExecutionOutcome(
                    executed=False,
                    status="skipped_unconfirmed_code",
                    target_node_id=target_node_id,
                    limitation_findings=(
                        p3.AutonomousFindingItem(
                            category="limitation",
                            title="未确认代码节点跳过隔离执行",
                            detail="目标分支上游包含尚未正式保存确认的 Python/SQL 代码节点，已按安全门禁跳过自动执行。",
                            evidence_node_id=target_node_id,
                            confidence="high",
                            execution_verified=False,
                        ),
                    ),
                )

    run_id = uuid4()
    limits = analysis_limits(ctx)
    target_node_obj = next((n for n in graph.order if n.id == target_node_id), None)
    target_node_type = target_node_obj.type if target_node_obj is not None else "unknown"
    has_upstream_aggregate = any(n.type == "aggregate" for n in graph.order)
    is_grouped_summary_output = target_node_type in ("aggregate", "ts_forecast") or (
        target_node_type in ("window_stats", "output") and has_upstream_aggregate
    )

    active_key = (
        (ctx.tenant_id, ctx.require_human_account_id(), ctx.employee_id, task_id)
        if task_id is not None and ctx.employee_id is not None
        else None
    )
    if active_key is not None:
        _ACTIVE_AUTONOMOUS_RUNS.setdefault(active_key, set()).add(run_id)
    try:
        async with runs.RunTracker(
            ctx,
            db,
            run_id,
            limits,
            canvas_id,
            candidate=True,
            platform=platform,
            autonomous_task_id=task_id,
        ) as tracker:
            await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            await tracker.protect_snapshot()
            snap_ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)
            require_permission(snap_ctx, ANALYSIS_CANVAS_EXECUTE)
            if project_id is not None:
                proj = await evaluate_project_access(db, ctx=snap_ctx, project_id=project_id)
                if not proj.can_read or not proj.can_run:
                    raise AppError(ErrorCode.PERMISSION_DENIED, "当前项目角色无权运行画布")
            dependencies = await authorized_dependencies(
                snap_ctx,
                db,
                plan.dataset_ids,
                project_id=project_id,
                required_operation="run",
            )
            if dependencies is None:
                raise AppError(ErrorCode.PERMISSION_DENIED, "工作副本依赖的数据集缺少运行权限")
            live_dataset_versions = await dataset_versions(db, plan.dataset_ids)
            await verify_standardize_rule_bindings(snap_ctx, db, plan)
            working_plan_digest = compute_plan_digest(plan)

            run_req = dto.Run(
                version=canvas_version,
                run_id=run_id,
                node_id=target_node_id,
                port=None,
                parameters=run_parameter_values,
                use_cache=False,
            )
            views, staged_sources, ooc_workspace = await load_authorized_sources_auto(
                snap_ctx,
                db,
                graph,
                box,
                settings,
                request=run_req,
                clock=clock,
                project_id=project_id,
                tracker=tracker,
                allow_out_of_core=not any(dependencies.values()),
            )
            try:
                source_refs = await collect_source_refs(db, graph)
                other_sources = {
                    k: (dependencies[d] if d is not None else False) for k, d in plan.sources.items() if k not in views
                }
                org_lookups, _ = await load_org_match_lookups(
                    snap_ctx,
                    db,
                    platform,
                    graph,
                    max_rows=limits.source_max_rows,
                    structure_only=False,
                    execution_permissions=(ANALYSIS_CANVAS_READ, ANALYSIS_CANVAS_EXECUTE),
                    raise_on_denied=True,
                )
                config = get_active_config_store()
                execution = Execution(
                    tenant=snap_ctx.tenant_id,
                    account=snap_ctx.require_human_account_id(),
                    employee=snap_ctx.employee_id,
                    policy=snap_ctx.grants.policy_version,
                    config=(config.platform_version, config.tenant_version(snap_ctx.tenant_id)),
                    dataset_versions={
                        k: (live_dataset_versions[d] if d is not None else 1) for k, d in plan.sources.items()
                    },
                    other_sources=other_sources,
                    views=views,
                    values=run_req.parameters,
                    threshold=limits.threshold,
                    mode="candidate",
                    org_lookups=org_lookups,
                )
                evidence_context = EvidenceContext(
                    run_id=str(run_id),
                    execution_mode="full",
                    source_refs=source_refs,
                    canvas_version=canvas_version,
                    plan_digest=working_plan_digest,
                    rule_versions={},
                )
                exec_auth_scope_sha256, exec_freshness_sha256, _ = await _compute_autonomous_evidence_freshness(
                    snap_ctx,
                    db,
                    canvas_id=canvas_id,
                    canvas_version=canvas_version,
                    project_id=project_id,
                    plan=plan,
                    limits=limits,
                )
                await db.rollback()
                tracker.prepare(graph, recipe=False)
                result = await evaluate(
                    graph,
                    declared_parameters,
                    run_req,
                    views,
                    limits,
                    False,
                    [],
                    execution=execution,
                    tracker=tracker,
                    other_sources=other_sources,
                    org_lookups=org_lookups,
                    evidence_context=evidence_context,
                    staged_sources=staged_sources,
                    workspace=ooc_workspace,
                )
            finally:
                if ooc_workspace is not None:
                    ooc_workspace.cleanup()
    except AppError as exc:
        await db.rollback()
        await platform.rollback()
        exec_status: p3.AutonomousStepExecutionStatus = (
            "cancelled"
            if exc.code is ErrorCode.ANALYSIS_CANCELLED
            else "skipped_no_execute_permission"
            if exc.code is ErrorCode.PERMISSION_DENIED
            else "failed"
        )
        action_word = (
            "已取消"
            if exec_status == "cancelled"
            else "因缺少实时执行权限已跳过"
            if exec_status == "skipped_no_execute_permission"
            else "执行失败"
        )
        return _WorkingPlanExecutionOutcome(
            executed=False,
            status=exec_status,
            run_id=run_id,
            target_node_id=target_node_id,
            error_code=exc.code.value,
            error_message=exc.message,
            limitation_findings=(
                p3.AutonomousFindingItem(
                    category="limitation",
                    title=f"节点 {target_node_id} 隔离执行{action_word}（未产出统计发现）",
                    detail=(
                        f"隔离分析进程运行（{run_id}）{action_word}：{exc.message}。"
                        "当前步骤仅保留工作副本配置，严禁将未执行结果冒充已验证统计发现。"
                    )[:1000],
                    evidence_node_id=target_node_id,
                    confidence="high",
                    execution_verified=False,
                ),
            ),
        )
    finally:
        if active_key is not None:
            bucket = _ACTIVE_AUTONOMOUS_RUNS.get(active_key)
            if bucket is not None:
                bucket.discard(run_id)
                if not bucket:
                    _ACTIVE_AUTONOMOUS_RUNS.pop(active_key, None)

    target_nr = next(
        (n for n in result.nodes if n.node_id == target_node_id and n.port == "output"),
        next((n for n in result.nodes if n.node_id == target_node_id), None),
    )
    if target_nr is None:
        return _WorkingPlanExecutionOutcome(
            executed=False,
            status="failed",
            run_id=run_id,
            target_node_id=target_node_id,
            error_code=ErrorCode.INTERNAL_ERROR.value,
            error_message="隔离执行未返回目标节点输出",
            limitation_findings=(
                p3.AutonomousFindingItem(
                    category="limitation",
                    title=f"节点 {target_node_id} 未产出有效输出（未验证）",
                    detail="隔离执行未返回目标节点输出端口结果，当前步骤保持未执行验证状态。",
                    evidence_node_id=target_node_id,
                    confidence="high",
                    execution_verified=False,
                ),
            ),
        )

    return _build_execution_summary_and_findings(
        run_id=run_id,
        target_node_id=target_node_id,
        node_type=target_node_type,
        nr=target_nr,
        is_grouped_summary_output=is_grouped_summary_output,
        person_related=person_related,
        auth_scope_sha256=exec_auth_scope_sha256,
        freshness_sha256=exec_freshness_sha256,
        freshness_expires_at=read_clock(clock) + _AUTONOMOUS_EVIDENCE_TTL,
        has_temp_excel=has_temp_excel,
        hidden_columns=hidden_columns,
        masked_columns=masked_columns,
        box=box,
        tenant_id=ctx.tenant_id,
        task_id=task_id,
        step_no=step_no,
        graph=graph,
        target_node_obj=target_node_obj,
        plan_digest=working_plan_digest,
        canvas_version=canvas_version,
        source_refs=source_refs,
        live_rule_versions={},
    )


def _merge_execution_outcome_into_step(
    *,
    summary: str,
    step_findings: list[p3.AutonomousFindingItem],
    evidence: dict[str, Any],
    outcome: _WorkingPlanExecutionOutcome,
) -> tuple[str, list[p3.AutonomousFindingItem], dict[str, Any]]:
    """按隔离引擎真实执行结果更新步骤摘要、认识论发现与证据（未执行/失败/取消绝不出现 statistical_finding）。"""
    merged_evidence = dict(evidence)
    if outcome.executed and outcome.summary_dict is not None:
        merged_evidence["nodes_executed"] = True
        merged_evidence["execution_status"] = "executed"
        merged_evidence["execution_run_id"] = str(outcome.run_id) if outcome.run_id else None
        merged_evidence["execution_summary"] = outcome.summary_dict
        exec_text = str(outcome.summary_dict.get("summary_text") or "").strip()
        updated_summary = summary.replace("（尚未执行，", "（已隔离执行验证，").replace(
            "（尚未执行）", "（已隔离执行验证）"
        )
        if exec_text and exec_text not in updated_summary:
            updated_summary = f"{updated_summary}；{exec_text}"
        updated_findings: list[p3.AutonomousFindingItem] = []
        for f in step_findings:
            if f.category == "fact" and "尚未执行" in f.title:
                updated_findings.append(
                    f.model_copy(
                        update={
                            "title": f.title.replace("（尚未执行）", "（已隔离执行验证）"),
                            "execution_verified": True,
                        }
                    )
                )
            elif f.category == "limitation" and "尚未实际执行计算" in f.detail:
                continue
            else:
                updated_findings.append(f)
        updated_findings.extend(outcome.statistical_findings)
        updated_findings.extend(outcome.limitation_findings)
        merged_evidence["step_findings"] = [item.model_dump(mode="json") for item in updated_findings]
        return updated_summary[:500], updated_findings, merged_evidence

    # 未执行、跳过、取消或失败：严禁产出 statistical_finding，全部发现强制 execution_verified=False
    merged_evidence["nodes_executed"] = False
    merged_evidence["execution_status"] = outcome.status
    if outcome.run_id is not None:
        merged_evidence["execution_run_id"] = str(outcome.run_id)
    if outcome.error_code is not None:
        merged_evidence["execution_error_code"] = outcome.error_code
    safe_findings = [
        f.model_copy(update={"execution_verified": False}) for f in step_findings if f.category != "statistical_finding"
    ]
    safe_findings.extend(
        f.model_copy(update={"execution_verified": False})
        for f in outcome.limitation_findings
        if f.category != "statistical_finding"
    )
    merged_evidence["step_findings"] = [item.model_dump(mode="json") for item in safe_findings]
    return summary[:500], safe_findings, merged_evidence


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

    initial_working_plan = copy.deepcopy(canvas_ctx.canvas.definition)
    resolved_anchor_node_id = payload.branch_from_node_id
    resolved_anchor_port = payload.branch_from_port
    resolved_source_task_id: UUID | None = None

    if payload.source_task_id is not None:
        source_task = await db.get(AnalysisAutonomousTask, payload.source_task_id)
        if (
            source_task is None
            or source_task.owner_employee_id != employee_id
            or source_task.canvas_id != canvas_ctx.canvas.id
        ):
            raise AppError(
                ErrorCode.NOT_FOUND,
                "指定的来源探索/洞察任务不存在或无权复用",
                detail={"reason": "source_task_not_found"},
            )
        _assert_task_canvas_version_current(
            live_canvas_version=canvas_ctx.canvas_version,
            base_canvas_version=int(source_task.base_canvas_version),
        )
        source_steps = await _load_task_steps(db, source_task.id)
        source_completed = [s for s in source_steps if s.status == AnalysisAutonomousStepStatus.COMPLETED.value]
        source_plan = Plan.model_validate(source_task.working_plan_json)
        if not source_plan.dataset_ids.issubset(canvas_ctx.plan.dataset_ids):
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "来源任务工作副本引用了当前正式画布未包含的数据集，禁止复用",
                detail={"reason": "source_working_plan_dataset_mismatch"},
            )
        declared_param_names = {
            str(p.get("name")) for p in (canvas_ctx.canvas.parameters or []) if isinstance(p, dict) and p.get("name")
        }
        unbound_params = sorted(
            {
                node.config.parameter
                for node in source_plan.nodes
                if isinstance(node, FilterNode)
                and node.config.parameter
                and node.config.parameter not in declared_param_names
            }
        )
        if unbound_params:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "来源任务工作副本包含尚未落盘到正式画布的临时筛选参数，请先将原任务应用并保存画布后再分支探索",
                detail={"reason": "source_working_plan_unbound_params", "parameters": _jlist(unbound_params)},
            )
        _assert_working_plan_columns_still_authorized(source_task.working_plan_json, canvas_ctx)
        prior_used_levels = _collect_completed_step_model_requirements(source_completed)
        await _assert_used_models_still_authorized(
            platform,
            tenant_id=ctx.tenant_id,
            used_model_levels=prior_used_levels,
        )
        if payload.source_finding_index is not None:
            raw_findings = source_task.findings_json or []
            if payload.source_finding_index >= len(raw_findings):
                raise AppError(
                    ErrorCode.VALIDATION_FAILED,
                    "来源任务中不存在指定序号的发现条目",
                    detail={"reason": "source_finding_not_found", "finding_index": payload.source_finding_index},
                )
            src_finding = p3.AutonomousFindingItem.model_validate(raw_findings[payload.source_finding_index])
            if src_finding.evidence_node_id is not None:
                if resolved_anchor_node_id is not None and resolved_anchor_node_id != src_finding.evidence_node_id:
                    raise AppError(
                        ErrorCode.VALIDATION_FAILED,
                        "指定的分支锚点节点与来源发现绑定的证据节点不一致",
                        detail={
                            "reason": "branch_anchor_mismatch",
                            "requested_node_id": resolved_anchor_node_id,
                            "finding_node_id": src_finding.evidence_node_id,
                        },
                    )
                resolved_anchor_node_id = src_finding.evidence_node_id
                if resolved_anchor_port is None and src_finding.evidence_port is not None:
                    resolved_anchor_port = src_finding.evidence_port
            elif resolved_anchor_node_id is None:
                raise AppError(
                    ErrorCode.VALIDATION_FAILED,
                    "该来源发现未关联画布节点，无法直接作为分支探索锚点",
                    detail={"reason": "branch_anchor_missing"},
                )
        initial_working_plan = copy.deepcopy(source_task.working_plan_json)
        resolved_source_task_id = source_task.id

    if resolved_anchor_node_id is not None:
        base_plan_obj = Plan.model_validate(initial_working_plan)
        anchor_node = next((n for n in base_plan_obj.nodes if n.id == resolved_anchor_node_id), None)
        if anchor_node is None or not anchor_node.info.outputs:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                f"指定的分支探索锚点节点（{resolved_anchor_node_id}）在工作基线中不存在或无输出端口",
                detail={"reason": "branch_anchor_node_not_found", "node_id": resolved_anchor_node_id},
            )
        valid_ports = {p.name for p in anchor_node.info.outputs}
        if resolved_anchor_port is not None:
            if resolved_anchor_port not in valid_ports:
                raise AppError(
                    ErrorCode.VALIDATION_FAILED,
                    f"锚点节点「{resolved_anchor_node_id}」不支持输出端口「{resolved_anchor_port}」",
                    detail={
                        "reason": "branch_anchor_port_invalid",
                        "node_id": resolved_anchor_node_id,
                        "port": resolved_anchor_port,
                    },
                )
        elif len(anchor_node.info.outputs) == 1:
            resolved_anchor_port = anchor_node.info.outputs[0].name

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
        working_plan_json=initial_working_plan,
        base_canvas_version=int(canvas_ctx.canvas.version),
        branch_anchor_node_id=resolved_anchor_node_id,
        branch_anchor_port=resolved_anchor_port,
        source_task_id=resolved_source_task_id,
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
    active_stream_id: UUID | None = None,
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
    now = read_clock(clock)
    if (
        task.active_stream_id is not None
        and task.active_stream_lease_until is not None
        and task.active_stream_lease_until > now
        and task.active_stream_id != active_stream_id
    ):
        raise AppError(
            ErrorCode.OBJECT_VERSION_CONFLICT,
            "该自主探索任务已有实时推进流正在执行，请等待当前步骤完成或先暂停后再操作",
            detail={"reason": "stream_already_active", "task_id": str(task.id)},
        )
    if task.status == AnalysisAutonomousStatus.BUDGET_EXHAUSTED.value:
        budget_err = AppError(
            ErrorCode.ANALYSIS_LIMIT,
            "任务步数或令牌预算已耗尽，无法继续执行",
            detail={"reason": "budget_exhausted", "status": task.status},
        )
        await _record_autonomous_preflight_block(
            db,
            account_id=account_id,
            employee_id=employee_id,
            canvas_id=task.canvas_id,
            task_id=task.id,
            mode=task.mode,
            source_access_inputs=canvas_ctx.source_access_inputs,
            error=budget_err,
            now=now,
            commit=True,
        )
        raise budget_err
    if task.status != AnalysisAutonomousStatus.RUNNING.value:
        raise AppError(
            ErrorCode.OBJECT_VERSION_CONFLICT,
            "任务已结束，无法继续推进步骤",
            detail={"reason": "task_already_finished", "status": task.status},
        )
    try:
        _assert_task_canvas_version_current(
            live_canvas_version=canvas_ctx.canvas_version,
            base_canvas_version=int(task.base_canvas_version),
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
        _assert_working_plan_columns_still_authorized(task.working_plan_json, canvas_ctx)
        prior_used_model_levels = _collect_completed_step_model_requirements(completed_steps)
        await _assert_used_models_still_authorized(
            platform,
            tenant_id=ctx.tenant_id,
            used_model_levels=prior_used_model_levels,
        )
    except AppError as preflight_err:
        await _record_autonomous_preflight_block(
            db,
            account_id=account_id,
            employee_id=employee_id,
            canvas_id=task.canvas_id,
            task_id=task.id,
            mode=task.mode,
            source_access_inputs=canvas_ctx.source_access_inputs,
            error=preflight_err,
            now=now,
            commit=True,
        )
        raise
    next_step_no = (max((int(s.step_no) for s in existing_steps), default=0)) + 1

    effective_max_steps = min(int(task.max_steps), limits.max_steps_limit)
    effective_token_budget = min(int(task.token_budget), limits.token_budget_limit)
    preflight_tokens = _min_step_preflight_tokens()

    if (
        int(task.used_steps) >= effective_max_steps
        or int(task.used_tokens) >= effective_token_budget
        or int(task.used_tokens) + preflight_tokens > effective_token_budget
    ):
        limit_reason = (
            "autonomous_step_limit_reached"
            if int(task.used_steps) >= effective_max_steps
            else "autonomous_token_budget_exhausted"
        )
        budget_limit_err = AppError(
            ErrorCode.ANALYSIS_LIMIT,
            "自主探索任务已达步数或令牌预算上限，已自动停止新增执行",
            detail={
                "reason": "budget_exhausted",
                "denied_reason": limit_reason,
                "used_steps": int(task.used_steps),
                "max_steps": effective_max_steps,
                "used_tokens": int(task.used_tokens),
                "min_preflight_tokens": preflight_tokens,
                "token_budget": effective_token_budget,
            },
        )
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
        await _record_autonomous_preflight_block(
            db,
            account_id=account_id,
            employee_id=employee_id,
            canvas_id=task.canvas_id,
            task_id=task.id,
            mode=task.mode,
            source_access_inputs=canvas_ctx.source_access_inputs,
            error=budget_limit_err,
            now=now,
            commit=False,
        )
        await db.commit()
        raise budget_limit_err

    plan_snapshot = copy.deepcopy(task.working_plan_json)
    # 若任务绑定了结构化分支锚点（BL-009C），在尚未产出首个新增节点前强制将首个新节点挂接到锚点节点，
    # 确保多分支图中不会误挂到其他分支末节点，同时完整保留原分支与正式画布不动。
    has_added_node_in_task = any(
        isinstance(s.evidence_json, dict) and bool(s.evidence_json.get("added_node_id")) for s in completed_steps
    )
    anchor_active = bool(task.branch_anchor_node_id) and not has_added_node_in_task
    effective_source_node_id = req.source_node_id or (task.branch_anchor_node_id if anchor_active else None)
    effective_source_port = req.source_port or (
        task.branch_anchor_port if (anchor_active and effective_source_node_id == task.branch_anchor_node_id) else None
    )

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
            explicit_source_node_id=effective_source_node_id,
            explicit_source_port=effective_source_port,
        )
    elif req.action_kind in ("add_filter", "add_deduplicate") and canvas_ctx.person_related:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "涉人来源禁止由自主探索追加行级筛选或明细去重节点，请使用受保护汇总分支",
            detail={
                "reason": "person_detail_forbidden",
                "source_node_id": effective_source_node_id or canvas_ctx.source_node_id,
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

    fresh_executed_steps, stale_prior_step_nos = _filter_fresh_executed_steps(
        completed_steps,
        expected_freshness_sha256=canvas_ctx.evidence_freshness_sha256,
        allow_reuse=canvas_ctx.can_reuse_execution_evidence,
        now=now,
    )
    proven_protected_sources = _proven_protected_summary_source_ids(fresh_executed_steps, plan_snapshot)
    evidence_ceiling = effective_ceiling
    if proven_protected_sources and canvas_ctx.person_related:
        prot_ceiling, _, _, _, _ = await _resolve_sources_model_access(
            db,
            platform,
            tenant_id=ctx.tenant_id,
            sources=_with_protected_summary_sources(
                canvas_ctx.source_access_inputs,
                proven_source_ids=proven_protected_sources,
            ),
        )
        evidence_ceiling = min_model_access_level(prot_ceiling, DatasetModelAccessLevel.SUMMARY)

    decision_context, codebook = _build_autonomous_decision_context(
        mode=cast(p3.AutonomousTaskMode, task.mode),
        goal=task.goal,
        instruction=req.instruction,
        requested_action=req.action_kind,
        requested_source_node_id=effective_source_node_id,
        requested_source_port=effective_source_port,
        working_plan=plan_snapshot,
        canvas_ctx=canvas_ctx,
        effective_ceiling=effective_ceiling,
        used_steps=int(task.used_steps),
        max_steps=effective_max_steps,
        completed_steps=completed_steps,
        fresh_execution_steps=fresh_executed_steps,
        evidence_ceiling=evidence_ceiling,
        secret_box=secret_box,
        tenant_id=ctx.tenant_id,
        task_id=task_id,
    )
    phase1_auth_scope_sha256 = canvas_ctx.auth_scope_sha256
    phase1_freshness_sha256 = canvas_ctx.evidence_freshness_sha256
    phase1_used_evidence = bool(decision_context.execution_evidence)
    earliest_evidence_expires_at: datetime | None = min(
        (
            dt
            for s in fresh_executed_steps
            if isinstance(s.evidence_json, dict)
            and isinstance(s.evidence_json.get("execution_summary"), dict)
            and (dt := _parse_iso_datetime(s.evidence_json["execution_summary"].get("freshness_expires_at")))
            is not None
        ),
        default=None,
    )
    expected_task_version = int(task.version)
    expected_base_canvas_version = int(task.base_canvas_version)
    task_canvas_id = task.canvas_id
    task_goal_snapshot = task.goal
    canvas_version_snapshot = int(canvas_ctx.canvas.version)
    canvas_project_id_snapshot = canvas_ctx.canvas.project_id
    canvas_parameters_snapshot = copy.deepcopy(canvas_ctx.canvas.parameters or [])
    stored_canvas_plan_snapshot = copy.deepcopy(canvas_ctx.plan)
    stored_confirmations_snapshot = copy.deepcopy(canvas_ctx.canvas.confirmations or {})
    completed_step_evidences_snapshot = [
        copy.deepcopy(s.evidence_json) for s in completed_steps if isinstance(s.evidence_json, dict)
    ]
    # 立即释放事务与行锁，严禁跨模型网络调用或隔离进程执行持有数据库连接。
    await db.rollback()
    await platform.rollback()

    # --- Phase 2：无数据库行锁状态下调用核准模型网关并执行实时主备四档与中间证据新鲜度重验 ---
    ai_run_id = uuid4()
    step_source_ids = [s.source_id for s in canvas_ctx.source_access_inputs]
    decision_result = await _invoke_autonomous_model_decision(
        ctx=ctx,
        account_id=account_id,
        employee_id=employee_id,
        canvas_id=task_canvas_id,
        task_id=task_id,
        ai_run_id=ai_run_id,
        route=route,
        decision_context=decision_context,
        source_ids=step_source_ids,
        platform_session_factory=platform_session_factory,
        engine_pool=engine_pool,
        clock=clock,
        inner_model_builder=inner_model_builder,
        proven_protected_summary_sources=proven_protected_sources,
        working_plan_json=plan_snapshot,
        expected_canvas_version=expected_base_canvas_version,
        expected_evidence_freshness_sha256=phase1_freshness_sha256 if phase1_used_evidence else None,
        evidence_earliest_expires_at=earliest_evidence_expires_at if phase1_used_evidence else None,
        prior_used_model_levels=prior_used_model_levels,
    )

    # --- Phase 2.5：无行锁状态下应用候选工作副本改动并经既有隔离分析引擎实际执行目标节点 ---
    existing_params_before, _ = _collect_working_plan_parameters(
        canvas_parameters_snapshot,
        completed_step_evidences_snapshot,
    )
    existing_param_names = {p.name for p in existing_params_before}
    resolved_action, plan_after, summary, step_findings, evidence, mark_completed = _apply_model_decision_to_plan(
        working_plan=copy.deepcopy(plan_snapshot),
        decision=decision_result.decision,
        decision_result=decision_result,
        codebook=codebook,
        ai_run_id=ai_run_id,
        step_no=next_step_no,
        goal=task_goal_snapshot,
        instruction=req.instruction,
        requested_action=req.action_kind,
        explicit_source_node_id=effective_source_node_id,
        explicit_source_port=effective_source_port,
        canvas_ctx=canvas_ctx,
        effective_ceiling=effective_ceiling,
        existing_param_names=existing_param_names,
    )
    raw_added_node_id = evidence.get("added_node_id")
    # 记录本步实际生效的模型访问档位、实际外发涉及的档位集合、数据范围类型、策略/新鲜度基线与局限说明
    step_effective_level = decision_result.effective_model_access_level or decision_context.effective_level
    evidence["effective_model_access_level"] = step_effective_level
    step_used_tiers: list[str] = [step_effective_level]
    if step_effective_level != DatasetModelAccessLevel.SUMMARY.value and any(
        ev.scope_kind == "full" or bool(ev.groups) or ev.row_count is not None or ev.row_delta is not None
        for ev in decision_context.execution_evidence
    ):
        step_used_tiers.append(DatasetModelAccessLevel.SUMMARY.value)
    evidence["used_model_access_levels"] = step_used_tiers
    evidence["data_scope_kind"] = codebook.actual_data_scope_kind
    if phase1_auth_scope_sha256 is not None:
        evidence["step_auth_scope_sha256"] = phase1_auth_scope_sha256
    if phase1_freshness_sha256 is not None:
        evidence["step_freshness_sha256"] = phase1_freshness_sha256
    if codebook.sample_limitation:
        evidence["sample_limitation"] = codebook.sample_limitation
    if codebook.tier_downgrade_limitation:
        tier_lim_item = p3.AutonomousFindingItem(
            category="limitation",
            title="模型数据访问档位受限说明",
            detail=codebook.tier_downgrade_limitation,
            evidence_node_id=None,
            confidence="high",
            execution_verified=False,
        )
        step_findings = [*step_findings, tier_lim_item]
        evidence["step_findings"] = [item.model_dump(mode="json") for item in step_findings]
    exec_outcome: _WorkingPlanExecutionOutcome | None = None
    if isinstance(raw_added_node_id, str) and raw_added_node_id.strip():
        declared_params_for_run, run_param_values = _collect_working_plan_parameters(
            canvas_parameters_snapshot,
            completed_step_evidences_snapshot,
            current_evidence=evidence,
        )
        exec_outcome = await _execute_working_plan_node_isolated(
            ctx=ctx,
            db=db,
            platform=platform,
            canvas_id=task_canvas_id,
            canvas_version=canvas_version_snapshot,
            project_id=canvas_project_id_snapshot,
            plan_dict=plan_after,
            stored_canvas_plan=stored_canvas_plan_snapshot,
            stored_confirmations=stored_confirmations_snapshot,
            declared_parameters=declared_params_for_run,
            run_parameter_values=run_param_values,
            target_node_id=raw_added_node_id.strip(),
            person_related=canvas_ctx.person_related,
            box=secret_box,
            settings=settings,
            clock=clock,
            task_id=task_id,
            step_no=next_step_no,
            has_temp_excel=canvas_ctx.has_temp_excel,
            hidden_columns=canvas_ctx.hidden_columns,
            masked_columns=canvas_ctx.masked_columns,
        )
        summary, step_findings, evidence = _merge_execution_outcome_into_step(
            summary=summary,
            step_findings=step_findings,
            evidence=evidence,
            outcome=exec_outcome,
        )
    if phase1_used_evidence:
        evidence["consumed_execution_evidence"] = True
        evidence["consumed_evidence_auth_scope_sha256"] = phase1_auth_scope_sha256
    if stale_prior_step_nos:
        evidence["invalidated_prior_evidence_steps"] = list(stale_prior_step_nos)
        stale_desc = "、".join(f"步骤 {n}" for n in stale_prior_step_nos)
        stale_limitation = p3.AutonomousFindingItem(
            category="limitation",
            title="前置中间结果已因授权、数据版本或时效变更自动失效",
            detail=(
                f"前置实测结果（{stale_desc}）因实时数据授权范围、数据集版本、画布版本或 5 分钟有效期已变更，"
                "未纳入本次模型决策上下文，已按 Fail-Closed 重新校验。"
            ),
            evidence_node_id=None,
            confidence="high",
            execution_verified=False,
        )
        step_findings = [*step_findings, stale_limitation]
        evidence["step_findings"] = [item.model_dump(mode="json") for item in step_findings]

    # --- Phase 3：重新进入短事务行锁核验版本/实时权限/预算，安全落盘模型决策与实测证据 ---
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
    canvas_ctx_live = await _load_autonomous_canvas_context(
        ctx,
        db,
        platform,
        task_live.canvas_id,
        working_plan_json=task_live.working_plan_json,
    )
    if task_live.owner_employee_id != employee_id or task_live.owner_account_id != account_id:
        raise AppError(ErrorCode.PERMISSION_DENIED, _OWNER_ONLY_MESSAGE)
    if task_live.mode == AnalysisAutonomousMode.PROACTIVE_INSIGHT.value and limits.proactive_insights_disabled:
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            _PROACTIVE_DISABLED_MESSAGE,
            detail={"reason": "proactive_insights_disabled"},
        )
    now_phase3 = read_clock(clock)
    if active_stream_id is not None:
        if (
            task_live.active_stream_id != active_stream_id
            or task_live.active_stream_lease_until is None
            or task_live.active_stream_lease_until <= now_phase3
        ):
            raise AppError(
                ErrorCode.OBJECT_VERSION_CONFLICT,
                "自主探索实时流式租约已过期或被新流接管，已放弃本次写入",
                detail={
                    "reason": "stream_lease_lost",
                    "task_id": str(task_live.id),
                },
            )
    elif (
        task_live.active_stream_id is not None
        and task_live.active_stream_lease_until is not None
        and task_live.active_stream_lease_until > now_phase3
    ):
        raise AppError(
            ErrorCode.OBJECT_VERSION_CONFLICT,
            "该自主探索任务已有实时推进流正在执行，已放弃并发单步写入",
            detail={
                "reason": "stream_already_active",
                "task_id": str(task_live.id),
            },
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
    _assert_task_canvas_version_current(
        live_canvas_version=canvas_ctx_live.canvas_version,
        base_canvas_version=int(task_live.base_canvas_version),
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

    if phase1_used_evidence and (
        not canvas_ctx_live.can_reuse_execution_evidence
        or canvas_ctx_live.evidence_freshness_sha256 != phase1_freshness_sha256
    ):
        raise AppError(
            ErrorCode.OBJECT_VERSION_CONFLICT,
            "自主探索期间数据授权范围或数据版本已发生变更，基于旧中间结果的决策已作废，请重试",
            detail={"reason": "execution_context_stale"},
        )
    if (
        exec_outcome is not None
        and exec_outcome.executed
        and exec_outcome.summary_dict is not None
        and (
            not canvas_ctx_live.can_reuse_execution_evidence
            or exec_outcome.summary_dict.get("freshness_sha256") != canvas_ctx_live.evidence_freshness_sha256
        )
    ):
        raise AppError(
            ErrorCode.OBJECT_VERSION_CONFLICT,
            "隔离执行期间数据授权范围或数据版本已发生变更，已放弃写入过期实测结果，请重试",
            detail={"reason": "execution_context_stale"},
        )

    existing_steps_live = await _load_task_steps(db, task_live.id)
    next_step_no_live = (max((int(s.step_no) for s in existing_steps_live), default=0)) + 1
    plan_before = copy.deepcopy(task_live.working_plan_json)

    actual_tokens = max(0, int(decision_result.input_tokens)) + max(0, int(decision_result.output_tokens))
    actual_cost_cny = max(Decimal("0"), decision_result.cost_cny)
    effective_max_steps_live = min(int(task_live.max_steps), limits.max_steps_limit)
    effective_token_budget_live = min(int(task_live.token_budget), limits.token_budget_limit)
    now_commit = read_clock(clock)

    # 核对 Phase 2 网关独立短事务已即时幂等落账的用量，仅补差额（正常网关路径差额为 0），严禁双计。
    applied_usage_row = (
        await db.execute(
            sa.select(
                sa.func.coalesce(sa.func.sum(AnalysisAutonomousUsageEntry.total_tokens), 0),
                sa.func.coalesce(sa.func.sum(AnalysisAutonomousUsageEntry.cost_cny), Decimal("0")),
            ).where(
                AnalysisAutonomousUsageEntry.task_id == task_live.id,
                AnalysisAutonomousUsageEntry.run_id == ai_run_id,
                AnalysisAutonomousUsageEntry.applied_to_task.is_(True),
            )
        )
    ).one()
    already_applied_tokens = int(applied_usage_row[0] or 0)
    already_applied_cost = Decimal(str(applied_usage_row[1] or "0"))
    delta_tokens = max(0, actual_tokens - already_applied_tokens)
    delta_cost = max(Decimal("0"), actual_cost_cny - already_applied_cost)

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
    if delta_tokens > 0:
        task_live.used_tokens = int(task_live.used_tokens) + delta_tokens
    if delta_cost > Decimal("0"):
        task_live.actual_cost_cny = Decimal(task_live.actual_cost_cny) + delta_cost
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
    await db.refresh(task_live, attribute_names=["updated_at"])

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
    item = _serialize_task(
        task_live,
        steps=all_steps,
        live_auth_scope_sha256=canvas_ctx_live.auth_scope_sha256,
        allow_execution_read=canvas_ctx_live.can_reuse_execution_evidence,
    )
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
    await runs.cancel_runs_by_ids(
        ctx, db, _ACTIVE_AUTONOMOUS_RUNS.get((ctx.tenant_id, account_id, employee_id, task.id), ())
    )
    await db.flush()
    await db.refresh(task, attribute_names=["updated_at"])

    await _audit_autonomous_task(
        db,
        account_id=account_id,
        employee_id=employee_id,
        task=task,
        operation="pause",
    )
    steps = await _load_task_steps(db, task.id)
    item = _serialize_task(
        task,
        steps=steps,
        live_auth_scope_sha256=_canvas_ctx.auth_scope_sha256,
        allow_execution_read=_canvas_ctx.can_reuse_execution_evidence,
    )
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
    _assert_task_canvas_version_current(
        live_canvas_version=canvas_ctx.canvas_version,
        base_canvas_version=int(task.base_canvas_version),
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
    steps = await _load_task_steps(db, task.id)
    completed_steps = [s for s in steps if s.status == AnalysisAutonomousStepStatus.COMPLETED.value]
    _assert_working_plan_columns_still_authorized(task.working_plan_json, canvas_ctx)
    await _assert_used_models_still_authorized(
        platform,
        tenant_id=ctx.tenant_id,
        used_model_levels=_collect_completed_step_model_requirements(completed_steps),
    )
    _assert_task_baseline_still_valid_for_resume_or_apply(completed_steps, canvas_ctx)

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
    await db.refresh(task, attribute_names=["updated_at"])

    await _audit_autonomous_task(
        db,
        account_id=account_id,
        employee_id=employee_id,
        task=task,
        operation="resume",
    )
    item = _serialize_task(
        task,
        steps=steps,
        live_auth_scope_sha256=canvas_ctx.auth_scope_sha256,
        allow_execution_read=canvas_ctx.can_reuse_execution_evidence,
    )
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
    await runs.cancel_runs_by_ids(
        ctx, db, _ACTIVE_AUTONOMOUS_RUNS.get((ctx.tenant_id, account_id, employee_id, task.id), ())
    )
    await db.flush()
    await db.refresh(task, attribute_names=["updated_at"])

    await _audit_autonomous_task(
        db,
        account_id=account_id,
        employee_id=employee_id,
        task=task,
        operation="stop",
    )
    steps = await _load_task_steps(db, task.id)
    item = _serialize_task(
        task,
        steps=steps,
        live_auth_scope_sha256=_canvas_ctx.auth_scope_sha256,
        allow_execution_read=_canvas_ctx.can_reuse_execution_evidence,
    )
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

    now = read_clock(clock)
    if (
        task.active_stream_id is not None
        and task.active_stream_lease_until is not None
        and task.active_stream_lease_until > now
    ):
        raise AppError(
            ErrorCode.OBJECT_VERSION_CONFLICT,
            "自主探索任务正在实时推进中，请先暂停或等待当前步结束后再执行撤销",
            detail={"reason": "stream_already_active", "task_id": str(task.id)},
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

    restored_plan = copy.deepcopy(last_completed.plan_before_json)
    reverting_completed = (
        task.status == AnalysisAutonomousStatus.COMPLETED.value or last_completed.action_kind == "complete"
    )
    if reverting_completed:
        # #411 / BL-006：撤销 complete（或已完成任务末步）回退至 paused 前，必须重验工作副本与权限/版本新鲜度。
        limits = _read_autonomous_limits(ctx.tenant_id)
        if task.mode == AnalysisAutonomousMode.PROACTIVE_INSIGHT.value and limits.proactive_insights_disabled:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                _PROACTIVE_DISABLED_MESSAGE,
                detail={"reason": "proactive_insights_disabled"},
            )
        _assert_task_canvas_version_current(
            live_canvas_version=_canvas_ctx.canvas_version,
            base_canvas_version=int(task.base_canvas_version),
        )
        effective_ceiling = min_model_access_level(
            parse_model_access_level(task.model_access_level_ceiling),
            _canvas_ctx.model_access_level_ceiling,
        )
        _assert_model_ceiling_allows_exploration(
            effective_ceiling,
            denied_reason=_canvas_ctx.model_denied_reason,
            denied_message=_canvas_ctx.model_denied_message,
        )
        _assert_working_plan_columns_still_authorized(restored_plan, _canvas_ctx)
        remaining_completed = [
            s for s in steps if s.id != last_completed.id and s.status == AnalysisAutonomousStepStatus.COMPLETED.value
        ]
        await _assert_used_models_still_authorized(
            platform,
            tenant_id=ctx.tenant_id,
            used_model_levels=_collect_completed_step_model_requirements(remaining_completed),
        )
        _assert_task_baseline_still_valid_for_resume_or_apply(remaining_completed, _canvas_ctx)
        task.status = AnalysisAutonomousStatus.PAUSED.value
        task.finished_at = None

    last_completed.status = AnalysisAutonomousStepStatus.UNDONE.value
    task.working_plan_json = restored_plan
    task.findings_json = _rebuild_findings_from_steps(steps)
    task.applied_to_draft = False
    task.version = int(task.version) + 1
    task.updated_at = now
    await db.flush()
    await db.refresh(task, attribute_names=["updated_at"])

    await _audit_autonomous_task(
        db,
        account_id=account_id,
        employee_id=employee_id,
        task=task,
        operation="undo",
    )
    item = _serialize_task(
        task,
        steps=steps,
        live_auth_scope_sha256=_canvas_ctx.auth_scope_sha256,
        allow_execution_read=_canvas_ctx.can_reuse_execution_evidence,
    )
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
    _assert_model_ceiling_allows_exploration(
        canvas_ctx.model_access_level_ceiling,
        denied_reason=canvas_ctx.model_denied_reason,
        denied_message=canvas_ctx.model_denied_message,
    )
    _assert_working_plan_columns_still_authorized(task.working_plan_json, canvas_ctx)
    steps = await _load_task_steps(db, task.id)
    completed_steps = [s for s in steps if s.status == AnalysisAutonomousStepStatus.COMPLETED.value]
    await _assert_used_models_still_authorized(
        platform,
        tenant_id=ctx.tenant_id,
        used_model_levels=_collect_completed_step_model_requirements(completed_steps),
    )
    _assert_task_canvas_version_current(
        live_canvas_version=canvas_ctx.canvas_version,
        base_canvas_version=int(task.base_canvas_version),
    )
    _assert_task_baseline_still_valid_for_resume_or_apply(completed_steps, canvas_ctx)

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

    active_step_evidences = [s.evidence_json for s in completed_steps if isinstance(s.evidence_json, dict)]
    parameters, _ = _collect_working_plan_parameters(
        locked_canvas.parameters or [],
        active_step_evidences,
    )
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
    await db.refresh(task, attribute_names=["updated_at"])

    await _audit_autonomous_task(
        db,
        account_id=account_id,
        employee_id=employee_id,
        task=task,
        operation="apply_to_draft",
    )
    task_item = _serialize_task(
        task,
        steps=steps,
        live_auth_scope_sha256=canvas_ctx.auth_scope_sha256,
        allow_execution_read=canvas_ctx.can_reuse_execution_evidence,
    )
    await db.commit()
    return p3.ApplyAutonomousDraftResponse(
        task_id=task.id,
        canvas_id=canvas_ctx.canvas.id,
        draft_revision=revision,
        applied_to_draft=True,
        working_plan_json=copy.deepcopy(task_item.working_plan_json),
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
    canvas_ctx = await _load_autonomous_canvas_context(
        ctx,
        db,
        platform,
        task.canvas_id,
        working_plan_json=task.working_plan_json,
    )
    if task.owner_employee_id != employee_id or task.owner_account_id != account_id:
        raise AppError(ErrorCode.PERMISSION_DENIED, _OWNER_ONLY_MESSAGE)

    steps = await _load_task_steps(db, task.id)
    return _serialize_task(
        task,
        steps=steps,
        live_auth_scope_sha256=canvas_ctx.auth_scope_sha256,
        allow_execution_read=canvas_ctx.can_reuse_execution_evidence,
    )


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
    checked_tasks: dict[UUID, _AutonomousCanvasContext] = {}
    if rows:
        distinct_canvas_ids = list(dict.fromkeys(row.canvas_id for row in rows))
        prefetched_canvases = {
            c.id: c
            for c in (
                await db.scalars(sa.select(AnalysisCanvas).where(AnalysisCanvas.id.in_(distinct_canvas_ids)))
            ).all()
        }
        prefetched_access_map = await canvases_access_batch(ctx, db, list(prefetched_canvases.values()))
        # 按 (canvas_id, working_plan_ds_ids) 复用同一快照内已核验画布上下文，消除列表 N+1 查询（BL-041）。
        ctx_cache: dict[tuple[UUID, frozenset[UUID]], _AutonomousCanvasContext | None] = {}
        for row in rows:
            canvas_obj = prefetched_canvases.get(row.canvas_id)
            if canvas_obj is None:
                continue
            try:
                wp_plan = Plan.model_validate(row.working_plan_json) if row.working_plan_json is not None else None
            except ValidationError, ValueError, TypeError:
                # 隔离损坏的工作副本行，不因单条脏记录拖垮整个任务列表。
                continue
            extra_ds = frozenset(wp_plan.dataset_ids - canvas_obj.dataset_ids) if wp_plan is not None else frozenset()
            cache_key = (row.canvas_id, extra_ds)
            if cache_key in ctx_cache:
                cached = ctx_cache[cache_key]
                if cached is None:
                    continue
                checked_tasks[row.id] = cached
                visible_rows.append(row)
                continue
            try:
                cctx = await _load_autonomous_canvas_context(
                    ctx,
                    db,
                    platform,
                    row.canvas_id,
                    working_plan_json=row.working_plan_json,
                    prefetched_canvas=canvas_obj,
                    prefetched_access=prefetched_access_map.get(row.canvas_id),
                )
            except AppError:
                ctx_cache[cache_key] = None
                continue
            ctx_cache[cache_key] = cctx
            checked_tasks[row.id] = cctx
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

    items: list[p3.AutonomousTaskItem] = []
    for row in visible_rows:
        cctx = checked_tasks[row.id]
        items.append(
            _serialize_task(
                row,
                steps=step_map[row.id],
                live_auth_scope_sha256=cctx.auth_scope_sha256,
                allow_execution_read=cctx.can_reuse_execution_evidence,
            )
        )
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
    now_preflight = read_clock(clock)
    try:
        _assert_model_ceiling_allows_exploration(
            canvas_ctx.model_access_level_ceiling,
            denied_reason=canvas_ctx.model_denied_reason,
            denied_message=canvas_ctx.model_denied_message,
        )
    except AppError as preflight_err:
        await _record_autonomous_preflight_block(
            db,
            account_id=account_id,
            employee_id=employee_id,
            canvas_id=canvas_id,
            task_id=None,
            mode=AnalysisAutonomousMode.PROACTIVE_INSIGHT.value,
            source_access_inputs=canvas_ctx.source_access_inputs,
            error=preflight_err,
            now=now_preflight,
            commit=True,
        )
        raise

    effective_max_steps = min(req.max_steps if req.max_steps is not None else 2, limits.max_steps_limit)
    effective_token_budget = min(req.token_budget if req.token_budget is not None else 4000, limits.token_budget_limit)
    goal = req.goal or f"主动巡检画布「{canvas_ctx.canvas.name}」的口径、潜在异常与分析建议"

    working_plan = copy.deepcopy(canvas_ctx.canvas.definition)
    preflight_tokens = _min_step_preflight_tokens()
    if preflight_tokens > effective_token_budget:
        pro_budget_err = AppError(
            ErrorCode.ANALYSIS_LIMIT,
            "当前主动洞察令牌预算不足以执行结构巡检",
            detail={"reason": "budget_exhausted", "min_preflight_tokens": preflight_tokens},
        )
        await _record_autonomous_preflight_block(
            db,
            account_id=account_id,
            employee_id=employee_id,
            canvas_id=canvas_id,
            task_id=None,
            mode=AnalysisAutonomousMode.PROACTIVE_INSIGHT.value,
            source_access_inputs=canvas_ctx.source_access_inputs,
            error=pro_budget_err,
            now=now_preflight,
            commit=True,
        )
        raise pro_budget_err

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
    proactive_project_id = canvas_ctx.canvas.project_id
    proactive_canvas_parameters = copy.deepcopy(canvas_ctx.canvas.parameters or [])
    proactive_stored_plan = copy.deepcopy(canvas_ctx.plan)
    proactive_stored_confirmations = copy.deepcopy(canvas_ctx.canvas.confirmations or {})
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
    proactive_task_id = uuid4()
    pro_source_ids = [s.source_id for s in canvas_ctx.source_access_inputs]
    decision_result = await _invoke_autonomous_model_decision(
        ctx=ctx,
        account_id=account_id,
        employee_id=employee_id,
        canvas_id=canvas_id,
        task_id=None,
        audit_task_id=proactive_task_id,
        ai_run_id=ai_run_id,
        route=route,
        decision_context=decision_context,
        source_ids=pro_source_ids,
        platform_session_factory=platform_session_factory,
        engine_pool=engine_pool,
        clock=clock,
        inner_model_builder=inner_model_builder,
        working_plan_json=working_plan,
        expected_canvas_version=expected_canvas_version,
    )

    # --- Phase 2.5：若主动洞察生成了可执行分析节点，则在无行锁状态下经隔离分析引擎实测验证 ---
    proactive_existing_params, _ = _collect_working_plan_parameters(proactive_canvas_parameters, ())
    resolved_action, plan_after, summary, step_findings, evidence, _ = _apply_model_decision_to_plan(
        working_plan=copy.deepcopy(working_plan),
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
        canvas_ctx=canvas_ctx,
        effective_ceiling=canvas_ctx.model_access_level_ceiling,
        existing_param_names={p.name for p in proactive_existing_params},
    )
    proactive_added_id = evidence.get("added_node_id")
    proactive_effective_level = decision_result.effective_model_access_level or decision_context.effective_level
    evidence["effective_model_access_level"] = proactive_effective_level
    evidence["used_model_access_levels"] = [proactive_effective_level]
    evidence["data_scope_kind"] = codebook.actual_data_scope_kind
    if canvas_ctx.auth_scope_sha256 is not None:
        evidence["step_auth_scope_sha256"] = canvas_ctx.auth_scope_sha256
    if canvas_ctx.evidence_freshness_sha256 is not None:
        evidence["step_freshness_sha256"] = canvas_ctx.evidence_freshness_sha256
    if codebook.sample_limitation:
        evidence["sample_limitation"] = codebook.sample_limitation
    if codebook.tier_downgrade_limitation:
        tier_lim_item = p3.AutonomousFindingItem(
            category="limitation",
            title="模型数据访问档位受限说明",
            detail=codebook.tier_downgrade_limitation,
            evidence_node_id=None,
            confidence="high",
            execution_verified=False,
        )
        step_findings = [*step_findings, tier_lim_item]
        evidence["step_findings"] = [item.model_dump(mode="json") for item in step_findings]
    pro_exec_outcome: _WorkingPlanExecutionOutcome | None = None
    if isinstance(proactive_added_id, str) and proactive_added_id.strip():
        pro_declared_params, pro_run_values = _collect_working_plan_parameters(
            proactive_canvas_parameters,
            (),
            current_evidence=evidence,
        )
        pro_exec_outcome = await _execute_working_plan_node_isolated(
            ctx=ctx,
            db=db,
            platform=platform,
            canvas_id=canvas_id,
            canvas_version=expected_canvas_version,
            project_id=proactive_project_id,
            plan_dict=plan_after,
            stored_canvas_plan=proactive_stored_plan,
            stored_confirmations=proactive_stored_confirmations,
            declared_parameters=pro_declared_params,
            run_parameter_values=pro_run_values,
            target_node_id=proactive_added_id.strip(),
            person_related=canvas_ctx.person_related,
            box=secret_box,
            settings=settings,
            clock=clock,
        )
        summary, step_findings, evidence = _merge_execution_outcome_into_step(
            summary=summary,
            step_findings=step_findings,
            evidence=evidence,
            outcome=pro_exec_outcome,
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
    canvas_ctx_live = await _load_autonomous_canvas_context(
        ctx,
        db,
        platform,
        canvas_id,
        working_plan_json=plan_after,
    )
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
    if (
        pro_exec_outcome is not None
        and pro_exec_outcome.executed
        and pro_exec_outcome.summary_dict is not None
        and (
            not canvas_ctx_live.can_reuse_execution_evidence
            or pro_exec_outcome.summary_dict.get("freshness_sha256") != canvas_ctx_live.evidence_freshness_sha256
        )
    ):
        raise AppError(
            ErrorCode.OBJECT_VERSION_CONFLICT,
            "主动洞察隔离执行期间数据授权范围或数据版本已发生变更，已放弃写入过期实测结果，请重试",
            detail={"reason": "execution_context_stale"},
        )

    plan_before = copy.deepcopy(canvas_ctx_live.canvas.definition)
    actual_tokens = max(0, int(decision_result.input_tokens)) + max(0, int(decision_result.output_tokens))
    actual_cost_cny = max(Decimal("0"), decision_result.cost_cny)
    # 认领 Phase 2 建任务前已独立提交的用量明细，确保主动洞察仅记账一次、绝不双计
    pre_task_usage_row = (
        await db.execute(
            sa.select(
                sa.func.coalesce(sa.func.sum(AnalysisAutonomousUsageEntry.total_tokens), 0),
                sa.func.coalesce(sa.func.sum(AnalysisAutonomousUsageEntry.cost_cny), Decimal("0")),
            ).where(
                AnalysisAutonomousUsageEntry.task_id == proactive_task_id,
                AnalysisAutonomousUsageEntry.run_id == ai_run_id,
            )
        )
    ).one()
    proactive_total_tokens = max(actual_tokens, int(pre_task_usage_row[0] or 0))
    proactive_total_cost_cny = max(actual_cost_cny, Decimal(str(pre_task_usage_row[1] or "0")))
    proactive_status = (
        AnalysisAutonomousStatus.BUDGET_EXHAUSTED.value
        if proactive_total_tokens >= effective_token_budget
        else AnalysisAutonomousStatus.COMPLETED.value
    )

    now = read_clock(clock)
    task = AnalysisAutonomousTask(
        id=proactive_task_id,
        canvas_id=canvas_ctx_live.canvas.id,
        project_id=canvas_ctx_live.canvas.project_id,
        goal=goal,
        mode=AnalysisAutonomousMode.PROACTIVE_INSIGHT.value,
        status=proactive_status,
        max_steps=effective_max_steps,
        used_steps=1,
        token_budget=effective_token_budget,
        used_tokens=proactive_total_tokens,
        actual_cost_cny=proactive_total_cost_cny,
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
    await db.execute(
        sa.update(AnalysisAutonomousUsageEntry)
        .where(
            AnalysisAutonomousUsageEntry.task_id == proactive_task_id,
            AnalysisAutonomousUsageEntry.run_id == ai_run_id,
            AnalysisAutonomousUsageEntry.applied_to_task.is_(False),
        )
        .values(applied_to_task=True)
    )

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
    try:
        task_canvas_ctx = await _load_autonomous_canvas_context(
            ctx,
            db,
            platform,
            canvas_id,
            working_plan_json=latest.working_plan_json,
        )
    except AppError:
        return p3.ProactiveInsightsResponse(
            disabled=False,
            canvas_id=canvas_id,
            findings=[],
            task_id=None,
        )
    latest_steps = await _load_task_steps(db, latest.id)
    serialized = _serialize_task(
        latest,
        steps=latest_steps,
        live_auth_scope_sha256=task_canvas_ctx.auth_scope_sha256,
        allow_execution_read=task_canvas_ctx.can_reuse_execution_evidence,
    )
    return p3.ProactiveInsightsResponse(
        disabled=False,
        canvas_id=canvas_id,
        findings=serialized.findings,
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

        row_legacy_tokens = 0
        step_actual_cny = Decimal("0")
        has_actual_step = False
        has_legacy_step = False
        for st in row_steps:
            ev = st.evidence_json if isinstance(st.evidence_json, dict) else {}
            st_tokens = int(st.tokens_used)
            if ev.get("tokens_accounting_mode") == "actual":
                has_actual_step = True
                step_actual_cny += _parse_cost_cny(ev.get("gateway_cost_cny")) or Decimal("0")
            else:
                has_legacy_step = True
                row_legacy_tokens += st_tokens
        row_actual_cny_col = Decimal(row.actual_cost_cny or Decimal("0"))
        if not row_steps and tokens_used > 0 and cost_used > 0 and row_actual_cny_col <= Decimal("0"):
            has_legacy_step = True
            row_legacy_tokens = tokens_used
        # 任务级真实 Token = 任务总已用 Token 扣减历史估算步骤 Token（覆盖 Phase 2→3 中止的无步骤调用且绝不双计）
        row_actual_tokens = max(0, tokens_used - row_legacy_tokens)
        row_actual_cny = max(row_actual_cny_col, step_actual_cny)
        if row_actual_tokens > 0 or row_actual_cny > Decimal("0"):
            has_actual_step = True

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

    # 纳入未归属任务行的真实网关消耗（例如主动洞察 Phase 2 已调模型但 Phase 3 因版本/权限变更放弃建任务），
    # 已认领（applied_to_task=True）的记录严禁重复计入。
    unapplied_clauses = [AnalysisAutonomousUsageEntry.applied_to_task.is_(False)]
    if canvas_id is not None:
        unapplied_clauses.append(AnalysisAutonomousUsageEntry.canvas_id == canvas_id)
    unapplied_entries = list(
        (await db.scalars(sa.select(AnalysisAutonomousUsageEntry).where(*unapplied_clauses))).all()
    )
    if unapplied_entries:
        entry_canvas_ids = {e.canvas_id for e in unapplied_entries if e.canvas_id is not None}
        canvas_project_map: dict[UUID, UUID | None] = {}
        if entry_canvas_ids:
            canvas_rows = (
                await db.execute(
                    sa.select(AnalysisCanvas.id, AnalysisCanvas.project_id).where(
                        AnalysisCanvas.id.in_(entry_canvas_ids)
                    )
                )
            ).all()
            canvas_project_map = dict(canvas_rows)
        for entry in unapplied_entries:
            entry_project_id = canvas_project_map.get(entry.canvas_id) if entry.canvas_id is not None else None
            if project_id is not None and entry_project_id != project_id:
                continue
            is_owner = entry.employee_id == employee_id and entry.account_id == account_id
            if canvas_id is None and project_id is None and not is_owner:
                if entry_project_id is None:
                    continue
                can_read_proj = project_read_cache.get(entry_project_id)
                if can_read_proj is None:
                    can_read_proj = (await evaluate_project_access(db, ctx=ctx, project_id=entry_project_id)).can_read
                    project_read_cache[entry_project_id] = can_read_proj
                if not can_read_proj:
                    continue
            e_tokens = int(entry.total_tokens)
            e_cost = Decimal(entry.cost_cny or Decimal("0"))
            total_used_tokens += e_tokens
            total_actual_tokens += e_tokens
            total_actual_cost_cny += e_cost
            if is_owner:
                personal_used_tokens += e_tokens
                personal_actual_tokens += e_tokens
                personal_actual_cost_cny += e_cost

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


def _encode_stream_frame(frame: p3._StrictAutonomousSchema) -> bytes:
    return frame.model_dump_json().encode("utf-8") + b"\n"


def _encode_stream_error_frame(
    exc: AppError,
    *,
    task: p3.AutonomousTaskItem | None = None,
) -> bytes:
    """构造自主探索实时流错误帧：鉴权/权限/不可见错误（401/403/404）强制剥离 task 快照。"""
    safe_task = None if exc.status_code in (401, 403, 404) else task
    return _encode_stream_frame(
        p3.AutonomousStreamErrorFrame(
            status_code=exc.status_code,
            error=ErrorResponse(code=exc.code, message=exc.message, detail=exc.detail),
            task=safe_task,
        )
    )


_STREAM_LEASE_SECONDS: Final[int] = 120
_STREAM_LEASE_HEARTBEAT_SECONDS: Final[float] = 30.0
logger = logging.getLogger(__name__)


def _stop_reason_for_status(status: str) -> p3.AutonomousStreamStopReason:
    if status == AnalysisAutonomousStatus.COMPLETED.value:
        return "completed"
    if status == AnalysisAutonomousStatus.PAUSED.value:
        return "paused"
    if status == AnalysisAutonomousStatus.STOPPED.value:
        return "stopped"
    if status == AnalysisAutonomousStatus.BUDGET_EXHAUSTED.value:
        return "budget_exhausted"
    if status == AnalysisAutonomousStatus.FAILED.value:
        return "failed"
    if status == AnalysisAutonomousStatus.RUNNING.value:
        return "conflict"
    return "cancelled"


async def _renew_autonomous_stream_lease(
    *,
    tenant_id: UUID,
    task_id: UUID,
    stream_id: UUID,
    platform_session_factory: async_sessionmaker[AsyncSession],
    engine_pool: TenantEnginePool | None,
    clock: UtcClock,
) -> bool:
    """仅对同一未过期 stream_id 续约；更新 0 行返回 False 表示已失租或被接管。"""
    live_now = read_clock(clock)
    async with (
        platform_session_factory() as ps,
        open_tenant_session(
            tenant_id,
            platform_session=ps,
            engine_pool=engine_pool,
            now=live_now,
        ) as ts,
    ):
        renewed_id = await ts.scalar(
            sa.update(AnalysisAutonomousTask)
            .where(
                AnalysisAutonomousTask.id == task_id,
                AnalysisAutonomousTask.active_stream_id == stream_id,
                AnalysisAutonomousTask.active_stream_lease_until.is_not(None),
                AnalysisAutonomousTask.active_stream_lease_until > live_now,
            )
            .values(active_stream_lease_until=live_now + timedelta(seconds=_STREAM_LEASE_SECONDS))
            .returning(AnalysisAutonomousTask.id)
        )
        await ts.commit()
        await ps.rollback()
        return renewed_id is not None


async def _heartbeat_autonomous_stream_loop(
    *,
    tenant_id: UUID,
    task_id: UUID,
    stream_id: UUID,
    platform_session_factory: async_sessionmaker[AsyncSession],
    engine_pool: TenantEnginePool | None,
    clock: UtcClock,
    stop_event: asyncio.Event,
    lease_lost_event: asyncio.Event,
    interval_seconds: float = _STREAM_LEASE_HEARTBEAT_SECONDS,
) -> None:
    """长步骤执行期间的独立后台租约心跳：定期续约未过期租约，失租立刻置位并退出。"""
    safe_interval = max(0.05, float(interval_seconds))
    while not stop_event.is_set():
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=safe_interval)
            return
        except TimeoutError:
            pass
        try:
            renewed = await _renew_autonomous_stream_lease(
                tenant_id=tenant_id,
                task_id=task_id,
                stream_id=stream_id,
                platform_session_factory=platform_session_factory,
                engine_pool=engine_pool,
                clock=clock,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "自主探索流式租约心跳续约异常",
                extra={
                    "task_id": str(task_id),
                    "stream_id": str(stream_id),
                    "error_type": type(exc).__name__,
                },
            )
            continue
        if not renewed:
            logger.warning(
                "自主探索流式租约已过期或被接管，心跳停止续约",
                extra={"task_id": str(task_id), "stream_id": str(stream_id)},
            )
            lease_lost_event.set()
            return


async def _release_autonomous_stream_lease(
    *,
    tenant_id: UUID,
    task_id: UUID,
    stream_id: UUID,
    platform_session_factory: async_sessionmaker[AsyncSession],
    engine_pool: TenantEnginePool | None,
    clock: UtcClock,
) -> None:
    live_now = read_clock(clock)
    async with (
        platform_session_factory() as ps,
        open_tenant_session(
            tenant_id,
            platform_session=ps,
            engine_pool=engine_pool,
            now=live_now,
        ) as ts,
    ):
        await ts.execute(
            sa.update(AnalysisAutonomousTask)
            .where(
                AnalysisAutonomousTask.id == task_id,
                AnalysisAutonomousTask.active_stream_id == stream_id,
            )
            .values(active_stream_id=None, active_stream_lease_until=None)
        )
        await ts.commit()
        await ps.rollback()


async def _load_live_stream_task_snapshot(
    ctx: TenantContext,
    *,
    task_id: UUID,
    account_id: UUID,
    employee_id: UUID,
    platform_session_factory: async_sessionmaker[AsyncSession],
    engine_pool: TenantEnginePool | None,
    clock: UtcClock,
) -> tuple[TenantContext, p3.AutonomousTaskItem, int, DatasetModelAccessLevel, str | None, str | None]:
    """在独立短事务内走完整写守卫（会话/租户/账号/员工/权限）并读取任务权威状态与脱敏快照（零 ORM 泄漏）。"""
    live_now = read_clock(clock)
    async with (
        platform_session_factory() as ps,
        open_tenant_session(
            ctx.tenant_id,
            platform_session=ps,
            engine_pool=engine_pool,
            now=live_now,
        ) as ts,
    ):
        await ensure_tenant_config_loaded(ctx.tenant_id, tenant_session=ts, platform_session=ps)
        current = (
            await enter_tenant_write_guard(
                ctx,
                ps,
                ts,
                required_permission=AI_ASSISTANT_USE,
                clock=clock,
            )
        ).ctx
        require_permission(current, ANALYSIS_CANVAS_EXECUTE)
        live_task = await ts.get(AnalysisAutonomousTask, task_id)
        if live_task is None:
            raise AppError(ErrorCode.NOT_FOUND, _TASK_NOT_FOUND_MESSAGE)
        live_canvas_ctx = await _load_autonomous_canvas_context(
            current,
            ts,
            ps,
            live_task.canvas_id,
            working_plan_json=live_task.working_plan_json,
        )
        if live_task.owner_employee_id != employee_id or live_task.owner_account_id != account_id:
            raise AppError(ErrorCode.PERMISSION_DENIED, _OWNER_ONLY_MESSAGE)
        live_steps = await _load_task_steps(ts, live_task.id)
        serialized = _serialize_task(
            live_task,
            steps=live_steps,
            live_auth_scope_sha256=live_canvas_ctx.auth_scope_sha256,
            allow_execution_read=live_canvas_ctx.can_reuse_execution_evidence,
        )
        live_canvas_version = int(live_canvas_ctx.canvas_version)
        live_ceiling = min_model_access_level(
            parse_model_access_level(live_task.model_access_level_ceiling),
            live_canvas_ctx.model_access_level_ceiling,
        )
        denied_reason = live_canvas_ctx.model_denied_reason
        denied_message = live_canvas_ctx.model_denied_message
        await ts.rollback()
        await ps.rollback()
        return current, serialized, live_canvas_version, live_ceiling, denied_reason, denied_message


# 不注册为 AI 工具：实时流式推进涉及人类控制、状态机锁守卫、预算硬拦截与在途计算取消，禁止模型自调。
async def prepare_autonomous_task_stream(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    task_id: UUID,
    payload: p3.StreamAutonomousTaskRequest,
    clock: UtcClock = utc_now,
) -> tuple[TenantContext, p3.AutonomousTaskItem, int, UUID]:
    """流式响应打开前的同步门禁预检与单任务单流租约登记：失败直接抛出标准 HTTP 错误码，绝不打开流或发起模型请求。"""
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
    now_prepare = read_clock(clock)
    if (
        task.active_stream_id is not None
        and task.active_stream_lease_until is not None
        and task.active_stream_lease_until > now_prepare
    ):
        raise AppError(
            ErrorCode.OBJECT_VERSION_CONFLICT,
            "该自主探索任务已有实时推进流正在执行，请勿并发重复拉流",
            detail={"reason": "stream_already_active", "task_id": str(task.id)},
        )
    if task.mode == AnalysisAutonomousMode.PROACTIVE_INSIGHT.value and limits.proactive_insights_disabled:
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            _PROACTIVE_DISABLED_MESSAGE,
            detail={"reason": "proactive_insights_disabled"},
        )
    if task.status != AnalysisAutonomousStatus.RUNNING.value:
        raise AppError(
            ErrorCode.OBJECT_VERSION_CONFLICT,
            "仅运行中的自主探索任务允许流式推进",
            detail={"reason": "invalid_task_state", "status": task.status},
        )
    _assert_task_canvas_version_current(
        live_canvas_version=canvas_ctx.canvas_version,
        base_canvas_version=int(task.base_canvas_version),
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
    steps = await _load_task_steps(db, task.id)
    completed_steps = [s for s in steps if s.status == AnalysisAutonomousStepStatus.COMPLETED.value]
    _assert_working_plan_columns_still_authorized(task.working_plan_json, canvas_ctx)
    await _assert_used_models_still_authorized(
        platform,
        tenant_id=ctx.tenant_id,
        used_model_levels=_collect_completed_step_model_requirements(completed_steps),
    )

    effective_max_steps = min(int(task.max_steps), limits.max_steps_limit)
    effective_token_budget = min(int(task.token_budget), limits.token_budget_limit)
    remaining_steps_budget = max(0, effective_max_steps - int(task.used_steps))
    remaining_tokens_budget = max(0, effective_token_budget - int(task.used_tokens))
    if remaining_steps_budget <= 0 or remaining_tokens_budget < _MIN_STEP_PREFLIGHT_TOKENS:
        now = read_clock(clock)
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
            "自主探索任务已达到步数或 Token 预算上限，已自动停止推进",
            detail={
                "reason": "budget_exhausted",
                "used_steps": int(task.used_steps),
                "max_steps": effective_max_steps,
                "used_tokens": int(task.used_tokens),
                "token_budget": effective_token_budget,
            },
        )

    snapshot = _serialize_task(
        task,
        steps=steps,
        live_auth_scope_sha256=canvas_ctx.auth_scope_sha256,
        allow_execution_read=canvas_ctx.can_reuse_execution_evidence,
    )
    stream_step_limit = (
        min(int(payload.max_steps_in_stream), remaining_steps_budget)
        if payload.max_steps_in_stream is not None
        else remaining_steps_budget
    )
    stream_id = uuid4()
    # 登记单任务单流租约（不递增 task.version，避免与步骤乐观锁冲突），提交后立即释放行锁。
    task.active_stream_id = stream_id
    task.active_stream_lease_until = now_prepare + timedelta(seconds=_STREAM_LEASE_SECONDS)
    await db.commit()
    await platform.rollback()
    return ctx, snapshot, max(1, stream_step_limit), stream_id


# 不注册为 AI 工具：NDJSON 流式循环属于服务端任务编排器，每步独立短事务并实时响应暂停/终止/撤权。
async def iter_autonomous_task_stream(
    ctx: TenantContext,
    *,
    task_id: UUID,
    stream_id: UUID,
    initial_snapshot: p3.AutonomousTaskItem,
    stream_step_limit: int,
    payload: p3.StreamAutonomousTaskRequest,
    platform_session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    secret_box: SecretBox,
    clock: UtcClock = utc_now,
    engine_pool: TenantEnginePool | None = None,
    inner_model_builder: InnerModelBuilder | None = None,
    is_disconnected: Callable[[], Awaitable[bool]] | None = None,
) -> AsyncIterator[bytes]:
    """按受控步数上限连续流式推进自主探索；每步前实时重验任务状态与权限，遇暂停/终止立即停止并释放单流租约。"""
    account_id, employee_id = _require_autonomous_employee(ctx)
    last_task = initial_snapshot
    try:
        yield _encode_stream_frame(p3.AutonomousStreamSnapshotFrame(task=initial_snapshot))

        steps_done = 0
        while steps_done < stream_step_limit:
            if is_disconnected is not None and await is_disconnected():
                return

            try:
                renewed = await _renew_autonomous_stream_lease(
                    tenant_id=ctx.tenant_id,
                    task_id=task_id,
                    stream_id=stream_id,
                    platform_session_factory=platform_session_factory,
                    engine_pool=engine_pool,
                    clock=clock,
                )
            except asyncio.CancelledError:
                raise
            except Exception as renew_exc:
                logger.warning(
                    "自主探索流式租约步前续约失败，已中止流推进",
                    extra={
                        "task_id": str(task_id),
                        "stream_id": str(stream_id),
                        "error_type": type(renew_exc).__name__,
                    },
                )
                yield _encode_stream_error_frame(
                    AppError(
                        ErrorCode.OBJECT_VERSION_CONFLICT,
                        "自主探索流式租约续约失败，请刷新任务状态后重试",
                        detail={"reason": "stream_lease_lost", "task_id": str(task_id)},
                    ),
                    task=last_task,
                )
                return
            if not renewed:
                logger.warning(
                    "自主探索流式租约已过期或被接管，停止推进后续步骤",
                    extra={"task_id": str(task_id), "stream_id": str(stream_id)},
                )
                yield _encode_stream_error_frame(
                    AppError(
                        ErrorCode.OBJECT_VERSION_CONFLICT,
                        "自主探索实时流式租约已过期或被新流接管，已停止当前流推进",
                        detail={"reason": "stream_lease_lost", "task_id": str(task_id)},
                    ),
                    task=last_task,
                )
                return

            # 每步开始前独立短事务实时核查会话、权限、模型外发档位、状态、版本与预算，杜绝暂停/终止/撤权后再发请求
            try:
                (
                    live_ctx,
                    live_snapshot,
                    live_canvas_version,
                    live_ceiling,
                    live_denied_reason,
                    live_denied_message,
                ) = await _load_live_stream_task_snapshot(
                    ctx,
                    task_id=task_id,
                    account_id=account_id,
                    employee_id=employee_id,
                    platform_session_factory=platform_session_factory,
                    engine_pool=engine_pool,
                    clock=clock,
                )
                last_task = live_snapshot
                if live_snapshot.status != AnalysisAutonomousStatus.RUNNING.value:
                    yield _encode_stream_frame(
                        p3.AutonomousStreamDoneFrame(
                            stop_reason=_stop_reason_for_status(live_snapshot.status),
                            task=live_snapshot,
                        )
                    )
                    return
                _assert_task_canvas_version_current(
                    live_canvas_version=live_canvas_version,
                    base_canvas_version=int(live_snapshot.base_canvas_version),
                )
                _assert_model_ceiling_allows_exploration(
                    live_ceiling,
                    denied_reason=live_denied_reason,
                    denied_message=live_denied_message,
                )
                limits_live = _read_autonomous_limits(ctx.tenant_id)
                if (
                    live_snapshot.mode == AnalysisAutonomousMode.PROACTIVE_INSIGHT.value
                    and limits_live.proactive_insights_disabled
                ):
                    raise AppError(
                        ErrorCode.PERMISSION_DENIED,
                        _PROACTIVE_DISABLED_MESSAGE,
                        detail={"reason": "proactive_insights_disabled"},
                    )
                eff_max_steps = min(int(live_snapshot.max_steps), limits_live.max_steps_limit)
                eff_token_budget = min(int(live_snapshot.token_budget), limits_live.token_budget_limit)
                if (
                    int(live_snapshot.used_steps) >= eff_max_steps
                    or (eff_token_budget - int(live_snapshot.used_tokens)) < _MIN_STEP_PREFLIGHT_TOKENS
                ):
                    yield _encode_stream_frame(
                        p3.AutonomousStreamDoneFrame(
                            stop_reason="budget_exhausted",
                            task=live_snapshot,
                        )
                    )
                    return
            except AppError as exc:
                yield _encode_stream_error_frame(exc, task=last_task)
                return

            next_step_no = max((int(s.step_no) for s in live_snapshot.steps), default=0) + 1
            yield _encode_stream_frame(
                p3.AutonomousStreamStepStartedFrame(
                    task_id=task_id,
                    step_no=next_step_no,
                    used_steps=live_snapshot.used_steps,
                    max_steps=live_snapshot.max_steps,
                    status=live_snapshot.status,
                )
            )

            step_req = p3.StepAutonomousTaskRequest(
                instruction=payload.instruction if steps_done == 0 else None,
            )
            hb_stop = asyncio.Event()
            hb_lost = asyncio.Event()
            hb_task = asyncio.create_task(
                _heartbeat_autonomous_stream_loop(
                    tenant_id=ctx.tenant_id,
                    task_id=task_id,
                    stream_id=stream_id,
                    platform_session_factory=platform_session_factory,
                    engine_pool=engine_pool,
                    clock=clock,
                    stop_event=hb_stop,
                    lease_lost_event=hb_lost,
                )
            )
            try:
                step_now = read_clock(clock)
                async with (
                    platform_session_factory() as ps,
                    open_tenant_session(
                        ctx.tenant_id,
                        platform_session=ps,
                        engine_pool=engine_pool,
                        now=step_now,
                    ) as ts,
                ):
                    await ensure_tenant_config_loaded(ctx.tenant_id, tenant_session=ts, platform_session=ps)
                    updated_task = await step_autonomous_task(
                        live_ctx,
                        ts,
                        ps,
                        task_id,
                        step_req,
                        clock,
                        platform_session_factory=platform_session_factory,
                        settings=settings,
                        secret_box=secret_box,
                        engine_pool=engine_pool,
                        inner_model_builder=inner_model_builder,
                        active_stream_id=stream_id,
                    )
            except AppError as exc:
                reason = exc.detail.get("reason") if isinstance(exc.detail, dict) else None
                if exc.code == ErrorCode.OBJECT_VERSION_CONFLICT and reason == "stream_lease_lost":
                    try:
                        _, latest_snap, _, _, _, _ = await _load_live_stream_task_snapshot(
                            ctx,
                            task_id=task_id,
                            account_id=account_id,
                            employee_id=employee_id,
                            platform_session_factory=platform_session_factory,
                            engine_pool=engine_pool,
                            clock=clock,
                        )
                        last_task = latest_snap
                    except AppError as reload_exc:
                        yield _encode_stream_error_frame(reload_exc, task=None)
                        return
                    yield _encode_stream_error_frame(exc, task=last_task)
                    return
                if exc.code == ErrorCode.OBJECT_VERSION_CONFLICT and reason == "task_state_changed":
                    try:
                        _, latest_snap, _, _, _, _ = await _load_live_stream_task_snapshot(
                            ctx,
                            task_id=task_id,
                            account_id=account_id,
                            employee_id=employee_id,
                            platform_session_factory=platform_session_factory,
                            engine_pool=engine_pool,
                            clock=clock,
                        )
                    except AppError as reload_exc:
                        # 重读权威任务状态失败不得吞错或回传过期 last_task（含撤权 401/403/404 与任何错误）
                        yield _encode_stream_error_frame(reload_exc, task=None)
                        return
                    last_task = latest_snap
                    yield _encode_stream_frame(
                        p3.AutonomousStreamDoneFrame(
                            stop_reason=_stop_reason_for_status(last_task.status),
                            task=last_task,
                        )
                    )
                    return
                if exc.code == ErrorCode.ANALYSIS_LIMIT and reason == "budget_exhausted":
                    try:
                        _, latest_snap, _, _, _, _ = await _load_live_stream_task_snapshot(
                            ctx,
                            task_id=task_id,
                            account_id=account_id,
                            employee_id=employee_id,
                            platform_session_factory=platform_session_factory,
                            engine_pool=engine_pool,
                            clock=clock,
                        )
                    except AppError as reload_exc:
                        # 重读权威任务状态失败不得吞错或回传过期 last_task（含撤权 401/403/404 与任何错误）
                        yield _encode_stream_error_frame(reload_exc, task=None)
                        return
                    last_task = latest_snap
                    yield _encode_stream_frame(
                        p3.AutonomousStreamDoneFrame(
                            stop_reason="budget_exhausted",
                            task=last_task,
                        )
                    )
                    return
                if exc.code == ErrorCode.VALIDATION_FAILED and reason == "autonomous_field_clarification_required":
                    yield _encode_stream_error_frame(exc, task=last_task)
                    yield _encode_stream_frame(
                        p3.AutonomousStreamDoneFrame(
                            stop_reason="clarification_required",
                            task=last_task,
                        )
                    )
                    return
                yield _encode_stream_error_frame(exc, task=last_task)
                return
            finally:
                hb_stop.set()
                hb_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await hb_task

            last_task = updated_task
            steps_done += 1
            if updated_task.steps:
                yield _encode_stream_frame(
                    p3.AutonomousStreamStepCompletedFrame(
                        task=updated_task,
                        step=updated_task.steps[-1],
                    )
                )
            if updated_task.status != AnalysisAutonomousStatus.RUNNING.value:
                yield _encode_stream_frame(
                    p3.AutonomousStreamDoneFrame(
                        stop_reason=_stop_reason_for_status(updated_task.status),
                        task=updated_task,
                    )
                )
                return
            if steps_done >= stream_step_limit:
                yield _encode_stream_frame(
                    p3.AutonomousStreamDoneFrame(
                        stop_reason="stream_step_limit",
                        task=updated_task,
                    )
                )
                return
            if updated_task.remaining_steps <= 0 or updated_task.remaining_tokens < _MIN_STEP_PREFLIGHT_TOKENS:
                yield _encode_stream_frame(
                    p3.AutonomousStreamDoneFrame(
                        stop_reason="budget_exhausted",
                        task=updated_task,
                    )
                )
                return

        yield _encode_stream_frame(
            p3.AutonomousStreamDoneFrame(
                stop_reason="stream_step_limit",
                task=last_task,
            )
        )
    finally:
        release_task = asyncio.ensure_future(
            _release_autonomous_stream_lease(
                tenant_id=ctx.tenant_id,
                task_id=task_id,
                stream_id=stream_id,
                platform_session_factory=platform_session_factory,
                engine_pool=engine_pool,
                clock=clock,
            )
        )
        release_cancelled: asyncio.CancelledError | None = None
        try:
            while not release_task.done():
                try:
                    await asyncio.shield(release_task)
                except asyncio.CancelledError as exc:
                    release_cancelled = exc
            release_task.result()
        except Exception as release_exc:
            logger.warning(
                "释放自主探索流式租约失败（将依赖租约到期自动回收）",
                extra={
                    "task_id": str(task_id),
                    "stream_id": str(stream_id),
                    "error_type": type(release_exc).__name__,
                },
            )
        if release_cancelled is not None:
            logger.warning(
                "释放自主探索流式租约期间收到取消信号，释放完成后已重新传播取消",
                extra={"task_id": str(task_id), "stream_id": str(stream_id)},
            )
            raise release_cancelled


__all__ = [
    "apply_task_to_draft",
    "generate_proactive_insights",
    "get_autonomous_budget_summary",
    "get_autonomous_task",
    "get_proactive_insights",
    "iter_autonomous_task_stream",
    "list_autonomous_tasks",
    "pause_autonomous_task",
    "prepare_autonomous_task_stream",
    "resume_autonomous_task",
    "start_autonomous_task",
    "step_autonomous_task",
    "stop_autonomous_task",
    "undo_last_step",
]
