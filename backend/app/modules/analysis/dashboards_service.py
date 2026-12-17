"""独立多画布交互式仪表盘服务（Q40 / Q41 / #339，ADR 0024）。

不注册为 AI 工具：仪表盘持久化写入、跨画布多组件批量执行与实时权限裁剪仅由显式工作区接口调用。
严格安全底线：
1. 项目内仪表盘按项目角色隔离（非成员 404，编辑需 can_edit_assets 且未归档）；独立仪表盘仅创建者或
   ANALYSIS_CANVAS_MANAGE 可读写/编辑；排障会话与服务账号一律拒绝访问；
2. 维护去重 canvas_ids 供血缘影响分析，写操作一律走 enter_tenant_write_guard、乐观锁与审计落盘；
3. query_dashboard_data 逐个组件实时核验查看者对目标画布（canvas_access + 项目成员/运行权 + 数据集五级权限
   + code/combine 授权 + Python 签章），应用全局筛选器与组件联动；
4. 任一组件无权访问、依赖缺失或输出未保护涉人明细时，该组件返回 status='denied' 与空结果，绝不泄露任何数值、
   行数、列名、画布版本或错误内部细节，同时不影响同一仪表盘内其他有权组件的正常展示。
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID, uuid4

import polars as pl
import sqlalchemy as sa
from pydantic import JsonValue
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.dashboard_propose import (
    DashboardProposeEncodedContext,
    DashboardProposeTurn,
    EncodedDashboardCanvas,
    EncodedDashboardColumn,
    EncodedDashboardNode,
    EncodedDashboardParam,
    run_dashboard_propose,
    validate_dashboard_propose_prompt_version,
)
from app.ai.gateway import GatewayModel, InnerModelBuilder, resolve_scene_route
from app.ai.metering import classify_analysis_app_error, record_analysis_model_access
from app.auth import TenantAuditAction, TenantContext, write_tenant_audit
from app.auth.analysis_access import (
    EffectiveDatasetAccess,
    evaluate_dataset_access,
    evaluate_project_access,
    evaluate_projects_access,
)
from app.auth.analysis_shares import (
    DENIED_ASSET_CAPABILITIES,
    AssetCapabilities,
    delete_asset_shares,
    evaluate_internal_shares_batch,
    load_subject_memberships,
    merge_capabilities,
)
from app.auth.authorization import align_read_grants_to_snapshot, refresh_tenant_grants
from app.auth.guard import UtcClock, enter_tenant_write_guard, read_clock, verify_live_tenant_session
from app.auth.permissions import (
    AI_ASSISTANT_USE,
    ANALYSIS_CANVAS_EXECUTE,
    ANALYSIS_CANVAS_MANAGE,
    ANALYSIS_CANVAS_READ,
    ANALYSIS_DATASET_READ,
)
from app.auth.tenant_audit import TenantAuditActorType, TenantAuditOutcome
from app.core.config_store import ensure_tenant_config_loaded
from app.core.errors import AppError, ErrorCode
from app.core.secret_box import SecretBox
from app.core.settings import Settings
from app.db.ai_enums import AiScene
from app.db.platform.ai import AiModel, AiProvider
from app.db.tenant.analysis import (
    AnalysisCanvas,
    AnalysisDashboard,
    AnalysisDataset,
    AnalysisShareAssetType,
    DatasetModelAccessLevel,
)
from app.engine.analytics.combine import combine
from app.engine.analytics.graph import PlanGraph
from app.engine.analytics.nodes import (
    ChartNode,
    DatasetNode,
    ExcelNode,
    FilterNode,
    JoinNode,
    LookupNode,
    OutputNode,
    Scalar,
    SourceNode,
    SplitNode,
    UnionNode,
)
from app.engine.analytics.plan import Parameter, Plan, State, step
from app.engine.analytics.sandbox import View
from app.modules.analysis import export_service, scope_verify
from app.modules.analysis import phase2_deliverables_schemas as dto
from app.modules.analysis.model_access import SourceAccessInput, ensure_model_target_authorized
from app.modules.analysis.schemas import DatasetDefinition
from app.modules.analysis.validation import (
    _load,
    all_columns_for_definition,
    analysis_limits,
    canvas_access,
    has_permission,
    require_permission,
    stored_plan,
)
from app.tenancy import TenantEnginePool, open_tenant_session

_DENIED_WIDGET_MESSAGE = "当前账号无权查看该组件数据或结果未完成涉人保护"
_ERROR_WIDGET_MESSAGE = "组件计算未能完成，请检查筛选参数或关联画布配置"


def _require_dashboard_employee(ctx: TenantContext) -> tuple[UUID, UUID]:
    """确保仪表盘仅由本租户人类员工访问，阻断排障会话与服务账号。"""
    if ctx.is_support_session or ctx.is_service_account or ctx.employee_id is None:
        raise AppError(ErrorCode.PERMISSION_DENIED, "分析仪表盘仅供本租户员工使用")
    account_id = ctx.require_human_account_id("分析仪表盘仅供员工使用")
    return account_id, ctx.employee_id


def _extract_canvas_ids(layout: dto.DashboardLayout) -> list[str]:
    seen: dict[str, None] = {}
    for widget in layout.widgets:
        if widget.canvas_id is not None:
            seen.setdefault(str(widget.canvas_id), None)
    return list(seen.keys())


async def evaluate_dashboards_capabilities_batch(
    ctx: TenantContext,
    db: AsyncSession,
    rows: Sequence[AnalysisDashboard],
) -> dict[UUID, AssetCapabilities]:
    """批量判定仪表盘细粒度访问能力（保留 BL-056 全局管理语义，并合并内部分享能力）。"""
    if not rows:
        return {}
    if ctx.is_support_session:
        return {row.id: DENIED_ASSET_CAPABILITIES for row in rows}

    has_manage = has_permission(ctx, ANALYSIS_CANVAS_MANAGE)
    subject = await load_subject_memberships(db, ctx=ctx)
    dept_sets = (set(subject.direct_depts), set(subject.ancestor_depts))
    proj_ids = {row.project_id for row in rows if row.project_id is not None}
    proj_map = (
        await evaluate_projects_access(db, ctx=ctx, project_ids=proj_ids, department_sets=dept_sets) if proj_ids else {}
    )
    base_by_id: dict[UUID, AssetCapabilities] = {}
    archived_by_id: dict[UUID, bool] = {}
    need_share_ids: list[UUID] = []
    for row in rows:
        archived = False
        if row.project_id is not None:
            proj = proj_map.get(row.project_id)
            if proj is not None:
                archived = proj.archived
            if proj is not None and proj.can_read:
                is_owner = proj.can_manage_members or (
                    proj.can_edit_assets and row.owner_employee_id == ctx.employee_id
                )
                base = AssetCapabilities(
                    can_view=True,
                    can_interact=True,
                    can_run=proj.can_run,
                    can_edit=proj.can_edit_assets and has_manage,
                    can_export=proj.can_run,
                    can_reshare=is_owner and has_manage and not archived,
                    is_owner=is_owner,
                    via_manage_permission=False,
                    via_project_role=True,
                    via_internal_share=False,
                )
            else:
                base = DENIED_ASSET_CAPABILITIES
        else:
            is_owner = row.owner_employee_id == ctx.employee_id
            if is_owner or has_manage:
                base = AssetCapabilities(
                    can_view=True,
                    can_interact=True,
                    can_run=True,
                    can_edit=has_manage,
                    can_export=True,
                    can_reshare=has_manage,
                    is_owner=is_owner,
                    via_manage_permission=has_manage and not is_owner,
                    via_project_role=False,
                    via_internal_share=False,
                )
            else:
                base = DENIED_ASSET_CAPABILITIES
        base_by_id[row.id] = base
        archived_by_id[row.id] = archived
        # 项目成员受项目角色硬上限约束，无需叠加内部分享；仅非项目成员或未满权限独立资产查询内部分享表
        if not base.via_project_role and not (
            base.can_view
            and base.can_interact
            and base.can_run
            and base.can_edit
            and base.can_export
            and base.can_reshare
        ):
            need_share_ids.append(row.id)

    shared_map = (
        await evaluate_internal_shares_batch(
            db,
            ctx=ctx,
            asset_type=AnalysisShareAssetType.DASHBOARD,
            asset_ids=need_share_ids,
            memberships=subject,
        )
        if need_share_ids
        else {}
    )

    results: dict[UUID, AssetCapabilities] = {}
    for row in rows:
        base = base_by_id[row.id]
        merged = merge_capabilities(
            base,
            shared_map.get(row.id, DENIED_ASSET_CAPABILITIES),
            project_archived=archived_by_id[row.id],
        )
        clamp_edit = merged.can_edit and not has_manage
        clamp_reshare = merged.can_reshare and (merged.is_owner or merged.via_manage_permission) and not has_manage
        if clamp_edit or clamp_reshare:
            merged = AssetCapabilities(
                can_view=merged.can_view,
                can_interact=merged.can_interact,
                can_run=merged.can_run,
                can_edit=False if clamp_edit else merged.can_edit,
                can_export=merged.can_export,
                can_reshare=False if clamp_reshare else merged.can_reshare,
                is_owner=merged.is_owner,
                via_manage_permission=merged.via_manage_permission,
                via_project_role=merged.via_project_role,
                via_internal_share=merged.via_internal_share,
            )
        results[row.id] = merged
    return results


async def evaluate_dashboard_capabilities(
    ctx: TenantContext,
    db: AsyncSession,
    row: AnalysisDashboard,
) -> AssetCapabilities:
    res = await evaluate_dashboards_capabilities_batch(ctx, db, (row,))
    return res[row.id]


async def _evaluate_dashboard_access(
    ctx: TenantContext,
    db: AsyncSession,
    row: AnalysisDashboard,
) -> tuple[bool, bool]:
    """返回当前用户对单个仪表盘的 (can_read, can_edit)。"""
    caps = await evaluate_dashboard_capabilities(ctx, db, row)
    return caps.can_view, caps.can_edit


def _to_dashboard_item(row: AnalysisDashboard, *, caps: AssetCapabilities) -> dto.DashboardItem:
    layout = dto.DashboardLayout.model_validate(row.layout_json or {})
    global_filters = [dto.DashboardGlobalFilter.model_validate(item) for item in (row.global_filters_json or [])]
    canvas_uuids: list[UUID] = []
    for raw_cid in row.canvas_ids or []:
        try:
            canvas_uuids.append(UUID(str(raw_cid)))
        except ValueError:
            continue
    return dto.DashboardItem(
        id=row.id,
        project_id=row.project_id,
        name=row.name,
        description=row.description,
        layout=layout,
        global_filters=global_filters,
        canvas_ids=canvas_uuids,
        version=row.version,
        owner_employee_id=row.owner_employee_id,
        can_edit=caps.can_edit,
        can_interact=caps.can_interact,
        can_run=caps.can_run,
        can_export=caps.can_export,
        can_reshare=caps.can_reshare,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


async def _validate_layout_canvas_references(
    ctx: TenantContext,
    db: AsyncSession,
    layout: dto.DashboardLayout,
) -> None:
    """校验仪表盘组件绑定的画布存在、当前编辑者可读且节点输出端口合法，防侧信道探测任意画布编号。"""
    canvas_cache: dict[UUID, Plan] = {}
    for widget in layout.widgets:
        if widget.canvas_id is None:
            continue
        plan = canvas_cache.get(widget.canvas_id)
        if plan is None:
            canvas = await db.get(AnalysisCanvas, widget.canvas_id)
            if canvas is None or not (await canvas_access(ctx, db, canvas)).can_view:
                raise AppError(
                    ErrorCode.VALIDATION_FAILED,
                    "仪表盘引用了不存在或当前无权访问的画布",
                    detail={"widget_id": widget.widget_id, "canvas_id": str(widget.canvas_id)},
                )
            plan = stored_plan(canvas)
            canvas_cache[widget.canvas_id] = plan

        if widget.node_id is not None:
            target_node = next((node for node in plan.nodes if node.id == widget.node_id), None)
            if target_node is None or widget.port not in {p.name for p in target_node.info.outputs}:
                raise AppError(
                    ErrorCode.VALIDATION_FAILED,
                    "仪表盘组件引用的节点或输出端口不存在于目标画布中",
                    detail={
                        "widget_id": widget.widget_id,
                        "canvas_id": str(widget.canvas_id),
                        "node_id": widget.node_id,
                        "port": widget.port,
                    },
                )


async def list_dashboards(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    project_id: UUID | None = None,
    standalone_only: bool = False,
) -> dto.DashboardList:
    """列出当前用户有权查看的独立与项目内多画布仪表盘。"""
    _require_dashboard_employee(ctx)
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)
    require_permission(ctx, ANALYSIS_CANVAS_READ)

    if project_id is not None and standalone_only:
        raise AppError(ErrorCode.VALIDATION_FAILED, "不能同时按项目与独立分析筛选仪表盘")
    if project_id is not None:
        proj = await evaluate_project_access(db, ctx=ctx, project_id=project_id)
        if not proj.can_read:
            raise AppError(ErrorCode.NOT_FOUND, "分析项目不存在")

    stmt = sa.select(AnalysisDashboard).order_by(AnalysisDashboard.updated_at.desc(), AnalysisDashboard.id.asc())
    if project_id is not None:
        stmt = stmt.where(AnalysisDashboard.project_id == project_id)
    elif standalone_only:
        stmt = stmt.where(AnalysisDashboard.project_id.is_(None))

    rows = (await db.scalars(stmt)).all()
    caps_map = await evaluate_dashboards_capabilities_batch(ctx, db, rows)
    items: list[dto.DashboardItem] = []
    for row in rows:
        caps = caps_map[row.id]
        if not caps.can_view:
            continue
        items.append(_to_dashboard_item(row, caps=caps))

    return dto.DashboardList(items=items, can_create=has_permission(ctx, ANALYSIS_CANVAS_MANAGE))


async def get_dashboard(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    dashboard_id: UUID,
) -> dto.DashboardItem:
    """获取单个仪表盘定义详情（非授权成员统一返回 404）。"""
    _require_dashboard_employee(ctx)
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)
    require_permission(ctx, ANALYSIS_CANVAS_READ)

    row = await db.get(AnalysisDashboard, dashboard_id)
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "分析仪表盘不存在")
    caps = await evaluate_dashboard_capabilities(ctx, db, row)
    if not caps.can_view:
        raise AppError(ErrorCode.NOT_FOUND, "分析仪表盘不存在")
    return _to_dashboard_item(row, caps=caps)


async def create_dashboard(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    payload: dto.DashboardCreate,
    clock: UtcClock,
) -> dto.DashboardChange:
    """新建独立或项目内多画布仪表盘，提取去重 canvas_ids 并写入审计。"""
    ctx = (
        await enter_tenant_write_guard(ctx, platform, db, required_permission=ANALYSIS_CANVAS_MANAGE, clock=clock)
    ).ctx
    account_id, employee_id = _require_dashboard_employee(ctx)
    require_permission(ctx, ANALYSIS_CANVAS_READ)

    if payload.project_id is not None:
        proj = await evaluate_project_access(db, ctx=ctx, project_id=payload.project_id)
        if not proj.can_read:
            raise AppError(ErrorCode.NOT_FOUND, "分析项目不存在")
        if not proj.can_edit_assets:
            raise AppError(ErrorCode.PERMISSION_DENIED, "当前项目角色或归档状态不允许创建仪表盘")

    await _validate_layout_canvas_references(ctx, db, payload.layout)

    now = read_clock(clock)
    clean_desc = payload.description.strip() if payload.description else None
    row = AnalysisDashboard(
        id=uuid4(),
        project_id=payload.project_id,
        name=payload.name.strip(),
        description=clean_desc or None,
        layout_json=payload.layout.model_dump(mode="json"),
        global_filters_json=[flt.model_dump(mode="json") for flt in payload.global_filters],
        canvas_ids=_extract_canvas_ids(payload.layout),
        version=1,
        owner_employee_id=employee_id,
        created_at=now,
        updated_at=now,
    )
    db.add(row)
    await db.flush()

    await write_tenant_audit(
        db,
        action=TenantAuditAction.ANALYSIS_DASHBOARD_WRITE,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=account_id,
        actor_employee_id=employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="analysis_dashboard",
        target_id=row.id,
        detail={
            "dashboard_id": str(row.id),
            "version": row.version,
            "operation": "create",
            "name": row.name,
        },
    )
    await db.commit()
    return dto.DashboardChange(id=row.id, version=row.version)


async def update_dashboard(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    dashboard_id: UUID,
    payload: dto.DashboardUpdate,
    clock: UtcClock,
) -> dto.DashboardChange:
    """更新仪表盘名称、布局与全局筛选器（强制乐观锁与项目角色/归档校验）。"""
    ctx = (
        await enter_tenant_write_guard(ctx, platform, db, required_permission=ANALYSIS_CANVAS_MANAGE, clock=clock)
    ).ctx
    account_id, employee_id = _require_dashboard_employee(ctx)
    require_permission(ctx, ANALYSIS_CANVAS_READ)

    row = await db.get(AnalysisDashboard, dashboard_id, with_for_update=True)
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "分析仪表盘不存在")
    can_read, can_edit = await _evaluate_dashboard_access(ctx, db, row)
    if not can_read:
        raise AppError(ErrorCode.NOT_FOUND, "分析仪表盘不存在")
    if not can_edit:
        raise AppError(ErrorCode.PERMISSION_DENIED, "当前角色或项目归档状态不允许修改该仪表盘")
    if row.version != payload.version:
        raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "分析仪表盘已变更，请刷新后重试")

    if payload.layout is not None:
        await _validate_layout_canvas_references(ctx, db, payload.layout)
        row.layout_json = payload.layout.model_dump(mode="json")
        row.canvas_ids = _extract_canvas_ids(payload.layout)
    if payload.global_filters is not None:
        row.global_filters_json = [flt.model_dump(mode="json") for flt in payload.global_filters]
    if payload.name is not None:
        row.name = payload.name.strip()
    if payload.description is not None:
        row.description = payload.description.strip() or None

    row.version += 1
    row.updated_at = read_clock(clock)
    await db.flush()

    await write_tenant_audit(
        db,
        action=TenantAuditAction.ANALYSIS_DASHBOARD_WRITE,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=account_id,
        actor_employee_id=employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="analysis_dashboard",
        target_id=row.id,
        detail={
            "dashboard_id": str(row.id),
            "version": row.version,
            "operation": "update",
            "name": row.name,
        },
    )
    await db.commit()
    return dto.DashboardChange(id=row.id, version=row.version)


async def delete_dashboard(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    dashboard_id: UUID,
    clock: UtcClock,
    version: int | None = None,
) -> dto.DashboardDeleteResponse:
    """删除仪表盘定义并写入审计（可选校验乐观锁版本）。"""
    ctx = (
        await enter_tenant_write_guard(ctx, platform, db, required_permission=ANALYSIS_CANVAS_MANAGE, clock=clock)
    ).ctx
    account_id, employee_id = _require_dashboard_employee(ctx)
    require_permission(ctx, ANALYSIS_CANVAS_READ)

    row = await db.get(AnalysisDashboard, dashboard_id, with_for_update=True)
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "分析仪表盘不存在")
    caps = await evaluate_dashboard_capabilities(ctx, db, row)
    if not caps.can_view:
        raise AppError(ErrorCode.NOT_FOUND, "分析仪表盘不存在")
    # 仅所有者、管理员或项目编辑者可删除仪表盘；普通内部分享被授权者即使含 edit 亦不可删除原资产
    can_delete = caps.is_owner or caps.via_manage_permission or (caps.via_project_role and caps.can_edit)
    if not can_delete:
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "当前角色或分享权限不允许删除该仪表盘",
            detail={"reason": "dashboard_delete_denied"},
        )
    if version is not None and row.version != version:
        raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "分析仪表盘已变更，请刷新后重试")

    snapshot_name = row.name
    snapshot_version = row.version
    await delete_asset_shares(db, asset_type=AnalysisShareAssetType.DASHBOARD, asset_id=row.id)
    await db.delete(row)
    await db.flush()

    await write_tenant_audit(
        db,
        action=TenantAuditAction.ANALYSIS_DASHBOARD_WRITE,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=account_id,
        actor_employee_id=employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="analysis_dashboard",
        target_id=dashboard_id,
        detail={
            "dashboard_id": str(dashboard_id),
            "version": snapshot_version,
            "operation": "delete",
            "name": snapshot_name,
        },
    )
    await db.commit()
    return dto.DashboardDeleteResponse(id=dashboard_id)


@dataclass(frozen=True, slots=True)
class _PreparedWidgetTask:
    """只读快照预检通过后物化到内存的单个组件执行计划（避免跨 rollback 访问 ORM 对象）。"""

    widget: dto.DashboardWidget
    canvas_id: UUID
    canvas_version: int
    canvas_project_id: UUID | None
    canvas_is_recipe: bool
    sub_plan: Plan
    parameters_declared: list[Parameter]
    parameter_values: dict[str, Scalar]
    policy_overrides: dict[UUID, EffectiveDatasetAccess]


def _denied_widget(widget: dto.DashboardWidget) -> dto.DashboardWidgetData:
    """构造无权组件的安全空响应：严禁泄露数值、行数、列名、画布版本或内部错误细节。"""
    return dto.DashboardWidgetData(
        widget_id=widget.widget_id,
        title=widget.title,
        widget_type=widget.widget_type,
        status="denied",
        canvas_id=widget.canvas_id,
        canvas_version=None,
        node_id=widget.node_id,
        port=widget.port if widget.canvas_id is not None else None,
        linkage_keys=list(widget.linkage_keys),
        columns={},
        rows=[],
        row_count=0,
        truncated=False,
        suppressed=False,
        metric_summary={},
        text_content=None,
        message=_DENIED_WIDGET_MESSAGE,
    )


def _error_widget(widget: dto.DashboardWidget) -> dto.DashboardWidgetData:
    return dto.DashboardWidgetData(
        widget_id=widget.widget_id,
        title=widget.title,
        widget_type=widget.widget_type,
        status="error",
        canvas_id=widget.canvas_id,
        canvas_version=None,
        node_id=widget.node_id,
        port=widget.port if widget.canvas_id is not None else None,
        linkage_keys=list(widget.linkage_keys),
        columns={},
        rows=[],
        row_count=0,
        truncated=False,
        suppressed=False,
        metric_summary={},
        text_content=None,
        message=_ERROR_WIDGET_MESSAGE,
    )


def _resolve_widget_parameters(
    widget: dto.DashboardWidget,
    *,
    sub_plan: Plan,
    parameters_declared: list[Parameter],
    global_filters: list[dto.DashboardGlobalFilter],
    applied_filters: Mapping[str, Scalar],
    raw_filter_values: Mapping[str, Scalar | None],
) -> dict[str, Scalar]:
    """按目标子图实际声明与使用的参数集合，精确映射全局筛选器取值，避免串入无关画布参数。"""
    declared_by_name = {param.name: param for param in parameters_declared}
    used_names = {
        node.config.parameter
        for node in sub_plan.nodes
        if isinstance(node, FilterNode | SplitNode) and node.config.parameter
    }
    target_names = set(declared_by_name) & used_names
    if not target_names:
        return {}

    resolved: dict[str, Scalar] = {}

    # 1. 先应用显式 bindings（最精准）与全局筛选器声明的 parameter_name
    for flt in global_filters:
        val = applied_filters.get(flt.filter_id)
        if val is None:
            continue
        matched_binding = False
        for binding in flt.bindings:
            if binding.canvas_id != widget.canvas_id:
                continue
            if binding.widget_ids and widget.widget_id not in binding.widget_ids:
                continue
            matched_binding = True
            if binding.parameter_name in target_names:
                resolved[binding.parameter_name] = val
        if not matched_binding and flt.parameter_name and flt.parameter_name in target_names:
            resolved.setdefault(flt.parameter_name, val)

    # 2. 若调用方直接以画布参数名传值，且尚未被显式筛选器覆盖，则补齐
    for param_name in target_names:
        if param_name not in resolved:
            direct = raw_filter_values.get(param_name)
            if direct is not None:
                resolved[param_name] = direct

    return resolved


def _safe_scalar(value: object) -> Scalar | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return None if (math.isnan(value) or math.isinf(value)) else value
    return str(value)


def _frame_to_widget_rows(frame: pl.DataFrame, *, max_rows: int) -> tuple[list[dict[str, Scalar | None]], bool]:
    total = frame.height
    truncated = total > max_rows
    sliced = frame.head(max_rows)
    if sliced.is_empty():
        return [], truncated
    cols = list(sliced.columns)
    text_dates = sliced.with_columns(pl.col(pl.Date, pl.Datetime).cast(pl.String))
    rows = [{col: _safe_scalar(item.get(col)) for col in cols} for item in text_dates.to_dicts()]
    return rows, truncated


async def query_dashboard_data(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    dashboard_id: UUID,
    filter_values: Mapping[str, Scalar | None] | None,
    box: SecretBox,
    settings: Settings,
    clock: UtcClock,
    linkage_filters: Mapping[str, Scalar | Sequence[Scalar]] | None = None,
    source_widget_id: str | None = None,
    max_rows_per_widget: int = 500,
) -> dto.DashboardDataResponse:
    """实时查询多画布仪表盘数据：逐组件核验实时权限、应用全局筛选与联动，无权组件静默返回 denied 不泄露数据。"""
    _require_dashboard_employee(ctx)
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)
    require_permission(ctx, ANALYSIS_CANVAS_READ)

    row = await db.get(AnalysisDashboard, dashboard_id)
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "分析仪表盘不存在")
    caps = await evaluate_dashboard_capabilities(ctx, db, row)
    if not caps.can_view:
        raise AppError(ErrorCode.NOT_FOUND, "分析仪表盘不存在")
    if not caps.can_run and not caps.via_project_role:
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "当前分享权限未开放运行或刷新该仪表盘",
            detail={"reason": "dashboard_run_denied"},
        )

    dashboard_id_val = row.id
    dashboard_version_val = row.version
    layout = dto.DashboardLayout.model_validate(row.layout_json or {})
    global_filters = [dto.DashboardGlobalFilter.model_validate(item) for item in (row.global_filters_json or [])]
    executed_at = read_clock(clock)
    raw_filters = dict(filter_values or {})
    has_linkage_interaction = bool(linkage_filters)
    if (raw_filters or has_linkage_interaction) and not caps.can_interact:
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "当前分享权限未开放仪表盘交互筛选或联动过滤",
            detail={"reason": "dashboard_interact_denied"},
        )
    clamped_max_rows = max(1, min(max_rows_per_widget, 2000))

    applied_filters: dict[str, Scalar] = {}
    for flt in global_filters:
        chosen = raw_filters.get(flt.filter_id)
        if chosen is None and flt.parameter_name:
            chosen = raw_filters.get(flt.parameter_name)
        if chosen is None:
            chosen = flt.default_value
        if chosen is not None:
            applied_filters[flt.filter_id] = chosen

    can_execute_any = has_permission(ctx, ANALYSIS_CANVAS_EXECUTE) and has_permission(ctx, ANALYSIS_DATASET_READ)

    # 1. 在同一只读快照中逐组件预检画布、项目与依赖来源五级权限，并全部物化为内存任务
    immediate_results: dict[str, dto.DashboardWidgetData] = {}
    prepared_tasks: dict[str, _PreparedWidgetTask] = {}

    for widget in layout.widgets:
        if widget.widget_type == "text" and widget.canvas_id is None:
            immediate_results[widget.widget_id] = dto.DashboardWidgetData(
                widget_id=widget.widget_id,
                title=widget.title,
                widget_type=widget.widget_type,
                status="ok",
                linkage_keys=list(widget.linkage_keys),
                text_content=widget.text_content,
            )
            continue

        if not can_execute_any or widget.canvas_id is None or widget.node_id is None:
            immediate_results[widget.widget_id] = _denied_widget(widget)
            continue

        canvas = await db.get(AnalysisCanvas, widget.canvas_id)
        if canvas is None:
            immediate_results[widget.widget_id] = _denied_widget(widget)
            continue

        c_access = await canvas_access(ctx, db, canvas)
        if not c_access.can_run:
            immediate_results[widget.widget_id] = _denied_widget(widget)
            continue

        if canvas.project_id is not None and not c_access.via_internal_share:
            proj = await evaluate_project_access(db, ctx=ctx, project_id=canvas.project_id)
            if not proj.can_read or not proj.can_run:
                immediate_results[widget.widget_id] = _denied_widget(widget)
                continue

        try:
            plan = stored_plan(canvas)
            sub_plan, graph = export_service._extract_target_subplan(plan, widget.node_id)
            target_node = next((n for n in graph.order if n.id == widget.node_id), None)
            if target_node is None or widget.port not in {p.name for p in target_node.info.outputs}:
                immediate_results[widget.widget_id] = _error_widget(widget)
                continue
            export_service._check_python_confirmed(canvas, sub_plan)
        except AppError as exc:
            immediate_results[widget.widget_id] = (
                _denied_widget(widget) if exc.code is ErrorCode.PERMISSION_DENIED else _error_widget(widget)
            )
            continue

        # 含未持久化零落盘临时 Excel 的画布无法在共享多画布仪表盘中自动取数
        if any(isinstance(node, ExcelNode) for node in graph.order):
            immediate_results[widget.widget_id] = _denied_widget(widget)
            continue

        dep_ids = sorted({node.config.dataset_id for node in graph.order if isinstance(node, DatasetNode)})
        extra_ops_by_source = export_service._required_extra_operations_by_source(graph)
        policy_overrides: dict[UUID, EffectiveDatasetAccess] = {}
        source_denied = False
        for ds_id in dep_ids:
            ds = await db.get(AnalysisDataset, ds_id)
            if ds is None:
                source_denied = True
                break
            evaluated, _reason = await scope_verify.evaluate_source_for_export(
                ctx,
                db,
                ds,
                project_id=canvas.project_id,
                require_export_operation=False,
            )
            if evaluated is None:
                source_denied = True
                break
            op_ok, _op_reason = await scope_verify.verify_extra_operations_cover_scope(
                ctx,
                db,
                ds,
                definition=evaluated.definition,
                project_id=canvas.project_id,
                extra_operations=extra_ops_by_source.get(ds_id, ()),
                baseline_scope_detail=evaluated.row_scope_detail,
                uses_legacy_object_grants=evaluated.policy_access.uses_legacy_object_grants,
            )
            if not op_ok:
                source_denied = True
                break
            policy_overrides[ds_id] = evaluated.policy_access

        if source_denied:
            immediate_results[widget.widget_id] = _denied_widget(widget)
            continue

        parameters_declared = [Parameter.model_validate(p) for p in (canvas.parameters or [])]
        widget_params = _resolve_widget_parameters(
            widget,
            sub_plan=sub_plan,
            parameters_declared=parameters_declared,
            global_filters=global_filters,
            applied_filters=applied_filters,
            raw_filter_values=raw_filters,
        )
        prepared_tasks[widget.widget_id] = _PreparedWidgetTask(
            widget=widget,
            canvas_id=canvas.id,
            canvas_version=canvas.version,
            canvas_project_id=canvas.project_id,
            canvas_is_recipe=canvas.is_recipe,
            sub_plan=sub_plan,
            parameters_declared=parameters_declared,
            parameter_values=widget_params,
            policy_overrides=policy_overrides,
        )

    # 2. 逐个在隔离进程执行预检通过的组件（内部结束只读快照并隔离执行，绝不外泄无权/涉人明细错误细节）
    executed_results: dict[str, dto.DashboardWidgetData] = {}
    for widget_id, task in prepared_tasks.items():
        widget = task.widget
        assert widget.node_id is not None
        try:
            target_state, visible_frame = await export_service._execute_target_node_full(
                ctx,
                db,
                platform,
                plan=task.sub_plan,
                parameters=task.parameters_declared,
                parameter_values=task.parameter_values,
                node_id=widget.node_id,
                port=widget.port,
                run_id=uuid4(),
                canvas_id=task.canvas_id,
                canvas_version=task.canvas_version,
                project_id=task.canvas_project_id,
                recipe=task.canvas_is_recipe,
                box=box,
                settings=settings,
                clock=clock,
                policy_overrides=task.policy_overrides,
            )
        except AppError as exc:
            if exc.code in {ErrorCode.ANALYSIS_TENANT_BUSY, ErrorCode.ANALYSIS_USER_BUSY, ErrorCode.RATE_LIMITED}:
                raise
            executed_results[widget_id] = (
                _denied_widget(widget) if exc.code is ErrorCode.PERMISSION_DENIED else _error_widget(widget)
            )
            continue

        suppressed = target_state.hidden
        columns_map = {col: str(dtype) for col, dtype in visible_frame.schema.items()}
        if suppressed:
            executed_results[widget_id] = dto.DashboardWidgetData(
                widget_id=widget.widget_id,
                title=widget.title,
                widget_type=widget.widget_type,
                status="suppressed",
                canvas_id=task.canvas_id,
                canvas_version=task.canvas_version,
                node_id=widget.node_id,
                port=widget.port,
                linkage_keys=list(widget.linkage_keys),
                columns=columns_map,
                rows=[],
                row_count=0,
                truncated=False,
                suppressed=True,
                metric_summary={},
                text_content=widget.text_content,
                message="触发小样本保护，结果已按规范隐藏",
            )
            continue

        # Q41 组件联动过滤（支持单选与矩形框选多选）：仅在目标组件获准输出列与声明 linkage_keys 交集上用 Polars 过滤
        final_frame = visible_frame
        if linkage_filters and widget.widget_id != source_widget_id and widget.linkage_keys:
            filter_exprs: list[pl.Expr] = []
            for link_col in widget.linkage_keys:
                if link_col not in linkage_filters or link_col not in final_frame.columns:
                    continue
                raw_link_val = linkage_filters[link_col]
                if isinstance(raw_link_val, Sequence) and not isinstance(raw_link_val, str | bytes):
                    str_vals = [str(item) for item in raw_link_val]
                    if str_vals:
                        filter_exprs.append(pl.col(link_col).cast(pl.String).is_in(str_vals).fill_null(False))
                else:
                    filter_exprs.append((pl.col(link_col).cast(pl.String) == str(raw_link_val)).fill_null(False))
            if filter_exprs:
                combined = filter_exprs[0]
                for expr in filter_exprs[1:]:
                    combined = combined & expr
                final_frame = final_frame.filter(combined)

        _, metric_summary = export_service.compute_canonical_result_digest(
            final_frame,
            suppressed=False,
            order_sensitive=False,
        )
        rows, truncated = _frame_to_widget_rows(final_frame, max_rows=clamped_max_rows)
        executed_results[widget_id] = dto.DashboardWidgetData(
            widget_id=widget.widget_id,
            title=widget.title,
            widget_type=widget.widget_type,
            status="ok",
            canvas_id=task.canvas_id,
            canvas_version=task.canvas_version,
            node_id=widget.node_id,
            port=widget.port,
            linkage_keys=list(widget.linkage_keys),
            columns=columns_map,
            rows=rows,
            row_count=final_frame.height,
            truncated=truncated,
            suppressed=False,
            metric_summary=metric_summary,
            text_content=widget.text_content,
        )

    if db.in_transaction():
        await db.rollback()

    ordered_widgets = [
        immediate_results[w.widget_id] if w.widget_id in immediate_results else executed_results[w.widget_id]
        for w in layout.widgets
    ]
    return dto.DashboardDataResponse(
        dashboard_id=dashboard_id_val,
        dashboard_version=dashboard_version_val,
        executed_at=executed_at,
        applied_filters=applied_filters,
        widgets=ordered_widgets,
    )


def pack_dashboard_widgets(
    widgets: Sequence[dto.DashboardWidget],
    *,
    columns: int = 12,
) -> list[dto.DashboardWidget]:
    """确定性二维栅格辅助排版：按给定宽高在 columns 列画布中顺序落位，保证零重叠且坐标合法。"""
    cols = max(1, min(24, columns))
    occupied: set[tuple[int, int]] = set()
    placed: list[dto.DashboardWidget] = []

    for widget in widgets:
        w = max(1, min(cols, int(widget.position.w)))
        h = max(1, min(16, int(widget.position.h)))
        found_x = 0
        found_y = 0
        placed_ok = False
        for y in range(0, 500):
            for x in range(0, cols - w + 1):
                if all((cx, cy) not in occupied for cx in range(x, x + w) for cy in range(y, y + h)):
                    found_x, found_y = x, y
                    placed_ok = True
                    break
            if placed_ok:
                break
        for cx in range(found_x, found_x + w):
            for cy in range(found_y, found_y + h):
                occupied.add((cx, cy))
        placed.append(
            widget.model_copy(
                update={
                    "position": dto.DashboardWidgetPosition(x=found_x, y=found_y, w=w, h=h),
                }
            )
        )
    return placed


def _coarse_dtype(dtype: pl.DataType) -> Literal["string", "number", "date", "boolean", "other"]:
    if dtype == pl.Boolean:
        return "boolean"
    if dtype.is_numeric():
        return "number"
    if dtype == pl.Date or isinstance(dtype, pl.Datetime):
        return "date"
    if dtype == pl.String:
        return "string"
    return "other"


@dataclass(frozen=True, slots=True)
class _DecodedNodeMeta:
    canvas_id: UUID
    canvas_name: str
    node_id: str
    node_kind: str
    port: str
    grouped: bool
    dimensions: tuple[str, ...]
    measures: tuple[str, ...]
    col_dtypes: dict[str, str]
    field_code_to_col: dict[str, str]
    preferred_visual: str | None


async def _record_dashboard_propose_preflight_block(
    db: AsyncSession,
    *,
    run_id: UUID,
    account_id: UUID,
    employee_id: UUID,
    source_ids: Sequence[str],
    error: AppError,
    now: datetime,
    model_id: UUID | None = None,
    model_name: str | None = None,
    provider_code: str | None = None,
) -> None:
    recheck_result, denied_reason = classify_analysis_app_error(error, is_fallback=False)
    await record_analysis_model_access(
        db,
        run_id=run_id,
        scene=AiScene.ANALYSIS_CHAT.value,
        access_scope="dashboard_propose",
        canvas_id=None,
        task_id=None,
        conversation_id=None,
        account_id=account_id,
        employee_id=employee_id,
        attempt="preflight",
        request_no=0,
        provider_code=provider_code,
        model_id=model_id,
        model_name=model_name,
        effective_model_access_level="none",
        source_ids=source_ids,
        payload_bytes=0,
        catalog_count=0,
        group_count=0,
        sample_row_count=0,
        input_tokens=0,
        output_tokens=0,
        cost_cny=Decimal("0"),
        latency_ms=0,
        dispatched_to_provider=False,
        outcome="blocked",
        recheck_result=recheck_result,
        denied_reason=denied_reason,
        now=now,
    )
    await db.commit()


async def _load_dashboard_propose_context(
    ctx: TenantContext,
    db: AsyncSession,
    *,
    canvas_ids: Sequence[UUID],
    box: SecretBox,
    settings: Settings,
) -> tuple[
    list[tuple[AnalysisCanvas, Plan, PlanGraph, dict[str, State], list[Parameter]]],
    list[SourceAccessInput],
    str,
]:
    """零行加载全部目标画布的授权结构与上游来源模型访问策略，并计算权限/版本一致指纹。"""
    limits = analysis_limits(ctx)
    loaded_canvases: list[tuple[AnalysisCanvas, Plan, PlanGraph, dict[str, State], list[Parameter]]] = []
    source_inputs_by_id: dict[str, SourceAccessInput] = {}
    fingerprint_parts: list[dict[str, object]] = []

    for cid in canvas_ids:
        canvas = await db.get(AnalysisCanvas, cid)
        if canvas is None:
            raise AppError(ErrorCode.NOT_FOUND, "参与仪表盘提案的画布不存在")
        c_access = await canvas_access(ctx, db, canvas)
        if not c_access.can_view:
            raise AppError(ErrorCode.NOT_FOUND, "参与仪表盘提案的画布不存在")
        if canvas.project_id is not None and not c_access.via_internal_share:
            proj = await evaluate_project_access(db, ctx=ctx, project_id=canvas.project_id)
            if not proj.can_read:
                raise AppError(ErrorCode.NOT_FOUND, "参与仪表盘提案的画布不存在")

        plan = stored_plan(canvas)
        graph = PlanGraph(plan)
        if any(isinstance(node, ExcelNode) for node in graph.order):
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "包含未持久化临时表格的画布无法用于生成共享仪表盘提案，请先保存为持久文件数据集",
                detail={"reason": "temp_excel_not_dashboard_eligible", "canvas_id": str(canvas.id)},
            )

        parameters = [Parameter.model_validate(p) for p in (canvas.parameters or [])]
        declarations = {p.name: p.kind for p in parameters}
        dep_ids = sorted({node.config.dataset_id for node in graph.order if isinstance(node, DatasetNode)})
        views_by_dataset: dict[UUID, View] = {}
        canvas_source_fps: list[dict[str, object]] = []

        for ds_id in dep_ids:
            ds = await db.get(AnalysisDataset, ds_id)
            if ds is None:
                raise AppError(ErrorCode.PERMISSION_DENIED, "画布依赖的数据集不存在或无权读取")
            definition = DatasetDefinition.model_validate(ds.definition)
            effective_access = await evaluate_dataset_access(
                db,
                ctx=ctx,
                dataset=ds,
                target_project_id=canvas.project_id,
                required_operation="read",
                all_columns=all_columns_for_definition(definition),
            )
            if not effective_access.allowed:
                raise AppError(ErrorCode.PERMISSION_DENIED, "当前账号无权读取画布依赖的数据集")
            view, _ = await _load(
                ctx,
                db,
                ds_id,
                box,
                settings,
                (ANALYSIS_DATASET_READ,),
                structure_only=True,
                project_id=canvas.project_id,
                policy_override=effective_access,
            )
            views_by_dataset[ds_id] = view
            sid = f"dataset:{ds.id}"
            source_inputs_by_id[sid] = SourceAccessInput(
                source_id=sid,
                source_kind=definition.kind,
                person_related=bool(
                    view.person_key is not None or (definition.external and definition.external.person_related)
                ),
                policy_model_access_level=effective_access.model_access_level,
            )
            canvas_source_fps.append(
                {
                    "dataset_id": str(ds.id),
                    "version": int(ds.version),
                    "file_input_version": definition.file.input_version if definition.file else None,
                    "level": effective_access.model_access_level.value,
                    "columns": sorted(view.frame.columns),
                }
            )

        # 零行结构推导（schema_only=True）：绝不读取原始业务行，兼容单输入与多输入关联/追加节点
        states_by_node: dict[str, State] = {}
        outputs_by_port: dict[tuple[str, str], State] = {}
        for node in graph.order:
            try:
                if isinstance(node, DatasetNode):
                    loaded_view = views_by_dataset[node.config.dataset_id]
                    out_state = State(view=loaded_view)
                    states_by_node[node.id] = out_state
                    outputs_by_port[(node.id, "output")] = out_state
                elif isinstance(node, SourceNode):
                    continue
                else:
                    in_edges = graph.inputs[node.id]
                    if not in_edges or not all((e.source, e.source_port) in outputs_by_port for e in in_edges):
                        continue
                    if isinstance(node, (JoinNode, LookupNode, UnionNode)):
                        ordered_edges = sorted(
                            in_edges,
                            key=lambda e: (
                                0 if e.target_port == "left" else (1 if e.target_port == "right" else 2),
                                e.ordinal,
                            ),
                        )
                        ordered_inputs = [outputs_by_port[(edge.source, edge.source_port)] for edge in ordered_edges]
                        out_state = combine(node, ordered_inputs, limits)
                    else:
                        primary_in = outputs_by_port[(in_edges[0].source, in_edges[0].source_port)]
                        step_declarations: dict[str, str] = {k: str(v) for k, v in declarations.items()}
                        out_state = step(
                            node,
                            primary_in,
                            {},
                            limits,
                            schema_only=True,
                            declarations=step_declarations,
                        )
                    states_by_node[node.id] = out_state
                    for port_spec in node.info.outputs:
                        outputs_by_port[(node.id, port_spec.name)] = out_state
            except Exception:
                continue

        loaded_canvases.append((canvas, plan, graph, states_by_node, parameters))
        fingerprint_parts.append(
            {
                "canvas_id": str(canvas.id),
                "version": int(canvas.version),
                "sources": canvas_source_fps,
            }
        )

    fingerprint = hashlib.sha256(
        json.dumps(fingerprint_parts, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return loaded_canvases, list(source_inputs_by_id.values()), fingerprint


# 不注册为 AI 工具：多画布仪表盘 AI 提案面向人工交互确认流程，绝不自动保存入库。
async def propose_dashboard(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    payload: dto.DashboardProposeRequest,
    box: SecretBox,
    settings: Settings,
    clock: UtcClock,
    platform_session_factory: async_sessionmaker[AsyncSession],
    engine_pool: TenantEnginePool | None = None,
    inner_model_builder: InnerModelBuilder | None = None,
) -> dto.DashboardProposalResponse:
    """由核准 AI 模型基于严格代号白名单生成多画布仪表盘提案，辅助结构排版落位，须人工确认保存。"""
    now = read_clock(clock)
    await ensure_tenant_config_loaded(ctx.tenant_id, tenant_session=db, platform_session=platform)
    ctx = await refresh_tenant_grants(ctx, db, platform_session=platform, now=now)
    actor_account_id, actor_employee_id = _require_dashboard_employee(ctx)
    require_permission(ctx, AI_ASSISTANT_USE)
    require_permission(ctx, ANALYSIS_CANVAS_READ)
    require_permission(ctx, ANALYSIS_CANVAS_MANAGE)

    if payload.project_id is not None:
        proj = await evaluate_project_access(db, ctx=ctx, project_id=payload.project_id)
        if not proj.can_read:
            raise AppError(ErrorCode.NOT_FOUND, "分析项目不存在")
        if not proj.can_edit_assets:
            raise AppError(ErrorCode.PERMISSION_DENIED, "当前项目角色或归档状态不允许新建或编辑仪表盘")

    loaded_canvases, source_inputs, baseline_fp = await _load_dashboard_propose_context(
        ctx,
        db,
        canvas_ids=payload.canvas_ids,
        box=box,
        settings=settings,
    )
    source_ids = [s.source_id for s in source_inputs]
    run_id = uuid4()

    # 1. 解析场景路由、提示词版本（须 v7）与 Q16 主模型结构档位预检
    try:
        route = await resolve_scene_route(
            platform,
            db,
            tenant_id=ctx.tenant_id,
            scene=AiScene.ANALYSIS_CHAT,
            app_env=settings.app_env,
            secret_box=box,
            allow_backup_only=True,
        )
        validate_dashboard_propose_prompt_version(route.prompt_version)
    except AppError as exc:
        await _record_dashboard_propose_preflight_block(
            db,
            run_id=run_id,
            account_id=actor_account_id,
            employee_id=actor_employee_id,
            source_ids=source_ids,
            error=exc,
            now=now,
        )
        raise

    try:
        ensure_model_target_authorized(
            model_id=route.primary.model_id,
            model_name=route.primary.model_name,
            provider_code=route.primary.provider_code.value,
            is_backup=False,
            tenant_id=ctx.tenant_id,
            sources=tuple(source_inputs),
            purpose="structure_proposal",
            requested_level=DatasetModelAccessLevel.SCHEMA,
        )
    except AppError as exc:
        await _record_dashboard_propose_preflight_block(
            db,
            run_id=run_id,
            account_id=actor_account_id,
            employee_id=actor_employee_id,
            source_ids=source_ids,
            error=exc,
            now=now,
            model_id=route.primary.model_id,
            model_name=route.primary.model_name,
            provider_code=route.primary.provider_code.value,
        )
        raise

    # 2. 构造严格代号白名单上下文（零真实画布名、零真实列名、零业务数据行）
    dim_canvas_presence: dict[str, set[UUID]] = {}
    param_canvas_presence: dict[tuple[str, str], set[UUID]] = {}
    for canvas, _plan, graph, states_by_node, parameters in loaded_canvases:
        for node in graph.order:
            st = states_by_node.get(node.id)
            if st is None:
                continue
            for dim_col in st.view.dimensions:
                dim_canvas_presence.setdefault(dim_col, set()).add(canvas.id)
        for p in parameters:
            param_canvas_presence.setdefault((p.name, p.kind), set()).add(canvas.id)

    shared_key_to_code: dict[str, str] = {}
    code_to_shared_key: dict[str, str] = {}
    for dim_col in sorted(dim_canvas_presence):
        if len(dim_canvas_presence[dim_col]) >= 1 and len(shared_key_to_code) < 20:
            code = f"K{len(shared_key_to_code) + 1}"
            shared_key_to_code[dim_col] = code
            code_to_shared_key[code] = dim_col

    shared_param_to_code: dict[tuple[str, str], str] = {}
    code_to_shared_param: dict[str, tuple[str, str, list[UUID]]] = {}
    for (pname, pkind), cset in sorted(param_canvas_presence.items()):
        if len(shared_param_to_code) < 10:
            gcode = f"G{len(shared_param_to_code) + 1}"
            shared_param_to_code[(pname, pkind)] = gcode
            code_to_shared_param[gcode] = (pname, pkind, [c.id for c, *_ in loaded_canvases if c.id in cset])

    encoded_canvases: list[EncodedDashboardCanvas] = []
    canvas_code_map: dict[str, AnalysisCanvas] = {}
    node_meta_by_pair: dict[tuple[str, str], _DecodedNodeMeta] = {}
    param_meta_by_pair: dict[tuple[str, str], tuple[UUID, Parameter]] = {}
    source_summaries: list[dto.DashboardProposalSourceSummary] = []

    for c_idx, (canvas, _plan, graph, states_by_node, parameters) in enumerate(loaded_canvases, start=1):
        c_code = f"C{c_idx}"
        canvas_code_map[c_code] = canvas
        encoded_nodes: list[EncodedDashboardNode] = []

        # 优先纳入汇总/图表/统计/输出及末端节点（剔除未受保护涉人明细节点）
        candidate_nodes = [
            node
            for node in graph.order
            if node.id in states_by_node and states_by_node[node.id].view.person_key is None
        ]
        # 优先排列图表、输出、汇总与统计节点
        candidate_nodes.sort(
            key=lambda n: (
                0
                if isinstance(n, ChartNode)
                else (1 if states_by_node[n.id].grouped else (2 if isinstance(n, OutputNode) else 3))
            )
        )

        for node in candidate_nodes[:16]:
            st = states_by_node[node.id]
            n_code = f"N{len(encoded_nodes) + 1}"
            field_code_to_col: dict[str, str] = {}
            enc_dims: list[EncodedDashboardColumn] = []
            enc_measures: list[EncodedDashboardColumn] = []
            col_dtypes: dict[str, str] = {}
            f_seq = 0
            for d_col in list(st.view.dimensions)[:16]:
                if d_col not in st.view.frame.columns:
                    continue
                f_seq += 1
                f_code = f"F{f_seq}"
                dtype_label = _coarse_dtype(st.view.frame.schema[d_col])
                col_dtypes[d_col] = dtype_label
                field_code_to_col[f_code] = d_col
                enc_dims.append(
                    EncodedDashboardColumn(
                        code=f_code,
                        role="dimension",
                        dtype=dtype_label,
                        shared_key_code=shared_key_to_code.get(d_col),
                    )
                )
            for m_col in list(st.view.measures)[:16]:
                if m_col not in st.view.frame.columns or m_col in st.view.dimensions:
                    continue
                f_seq += 1
                f_code = f"F{f_seq}"
                dtype_label = _coarse_dtype(st.view.frame.schema[m_col])
                col_dtypes[m_col] = dtype_label
                field_code_to_col[f_code] = m_col
                enc_measures.append(
                    EncodedDashboardColumn(
                        code=f_code,
                        role="measure",
                        dtype="number" if dtype_label == "number" else "other",
                    )
                )

            preferred_visual: str | None = None
            if isinstance(node, ChartNode):
                preferred_visual = node.config.chart_type
            elif st.grouped and enc_measures:
                preferred_visual = "bar" if enc_dims else "kpi"
            else:
                preferred_visual = "table"

            port_name = node.info.outputs[0].name if node.info.outputs else "output"
            encoded_nodes.append(
                EncodedDashboardNode(
                    code=n_code,
                    node_kind=node.type,  # type: ignore[arg-type]
                    grouped=bool(st.grouped),
                    preferred_visual=preferred_visual,  # type: ignore[arg-type]
                    dimensions=tuple(enc_dims),
                    measures=tuple(enc_measures),
                )
            )
            node_meta_by_pair[(c_code, n_code)] = _DecodedNodeMeta(
                canvas_id=canvas.id,
                canvas_name=canvas.name,
                node_id=node.id,
                node_kind=node.type,
                port=port_name,
                grouped=bool(st.grouped),
                dimensions=tuple(c for c in st.view.dimensions if c in st.view.frame.columns),
                measures=tuple(c for c in st.view.measures if c in st.view.frame.columns),
                col_dtypes=col_dtypes,
                field_code_to_col=field_code_to_col,
                preferred_visual=preferred_visual,
            )

        if not encoded_nodes:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                f"画布「{canvas.name}」缺少可用于仪表盘展示的已保护汇总或输出节点",
                detail={"canvas_id": str(canvas.id)},
            )

        enc_params: list[EncodedDashboardParam] = []
        for p_idx, param in enumerate(parameters[:12], start=1):
            p_code = f"P{p_idx}"
            param_meta_by_pair[(c_code, p_code)] = (canvas.id, param)
            enc_params.append(
                EncodedDashboardParam(
                    code=p_code,
                    kind=param.kind,
                    shared_param_code=shared_param_to_code.get((param.name, param.kind)),
                )
            )

        encoded_canvases.append(
            EncodedDashboardCanvas(
                code=c_code,
                nodes=tuple(encoded_nodes),
                parameters=tuple(enc_params),
            )
        )
        source_summaries.append(
            dto.DashboardProposalSourceSummary(
                canvas_id=canvas.id,
                canvas_name=canvas.name,
                canvas_version=canvas.version,
                candidate_node_count=len(encoded_nodes),
            )
        )

    encoded_context = DashboardProposeEncodedContext(
        focus_style=payload.focus_style,
        max_widgets=payload.max_widgets,
        canvases=tuple(encoded_canvases),
    )

    # 3. 实时权限与主备逐次模型访问校验回调
    async def _recheck() -> None:
        live_now = read_clock(clock)
        async with (
            platform_session_factory() as ps,
            open_tenant_session(ctx.tenant_id, platform_session=ps, engine_pool=engine_pool, now=live_now) as ts,
        ):
            await verify_live_tenant_session(ctx, ps, now=live_now)
            await ensure_tenant_config_loaded(ctx.tenant_id, tenant_session=ts, platform_session=ps)
            current = await refresh_tenant_grants(ctx, ts, platform_session=ps, now=live_now)
            require_permission(current, AI_ASSISTANT_USE)
            require_permission(current, ANALYSIS_CANVAS_READ)
            require_permission(current, ANALYSIS_CANVAS_MANAGE)
            _, _, live_fp = await _load_dashboard_propose_context(
                current,
                ts,
                canvas_ids=payload.canvas_ids,
                box=box,
                settings=settings,
            )
            if live_fp != baseline_fp:
                raise AppError(
                    ErrorCode.OBJECT_VERSION_CONFLICT,
                    "画布结构、依赖版本或授权策略在提案期间已变更，请重新发起 AI 仪表盘提案",
                    detail={"reason": "dashboard_propose_context_changed"},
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
            open_tenant_session(ctx.tenant_id, platform_session=ps, engine_pool=engine_pool, now=live_now) as ts,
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
            if (
                target_row is None
                or not target_row[0].enabled
                or not target_row[1].enabled
                or target_row[0].model_name != model_name
                or target_row[0].provider_code.value != provider_code
            ):
                raise AppError(
                    ErrorCode.PERMISSION_DENIED,
                    "目标分析模型或供应商已停用或身份已变更，已停止本次提案",
                    detail={
                        "reason": "fallback_model_not_authorized" if is_backup else "model_access_denied",
                        "denied_reason": "model_disabled",
                        "model_id": str(model_id),
                    },
                )
            await ensure_tenant_config_loaded(ctx.tenant_id, tenant_session=ts, platform_session=ps)
            current = await refresh_tenant_grants(ctx, ts, platform_session=ps, now=live_now)
            _, live_sources, live_fp = await _load_dashboard_propose_context(
                current,
                ts,
                canvas_ids=payload.canvas_ids,
                box=box,
                settings=settings,
            )
            if live_fp != baseline_fp:
                raise AppError(
                    ErrorCode.OBJECT_VERSION_CONFLICT,
                    "画布结构、依赖版本或授权策略在提案期间已变更，请重新发起 AI 仪表盘提案",
                    detail={"reason": "dashboard_propose_context_changed"},
                )
        decision = ensure_model_target_authorized(
            model_id=model_id,
            model_name=model_name,
            provider_code=provider_code,
            is_backup=is_backup,
            tenant_id=ctx.tenant_id,
            sources=tuple(live_sources),
            purpose="structure_proposal",
            requested_level=DatasetModelAccessLevel.SCHEMA,
        )
        assert decision.used_model_id is not None
        return decision.effective_level.value, decision.used_model_id

    # 事务回滚前提前快照所有涉及的项目 ID（含显式目标项目与各画布所属项目），
    # 避免回滚后读取过期 ORM 属性触发 MissingGreenlet
    propose_project_ids_set: set[UUID] = {
        canvas.project_id for canvas, *_ in loaded_canvases if canvas.project_id is not None
    }
    if payload.project_id is not None:
        propose_project_ids_set.add(payload.project_id)
    propose_project_ids = tuple(sorted(propose_project_ids_set))

    if db.in_transaction():
        await db.rollback()

    turn = DashboardProposeTurn(
        context=encoded_context,
        check=_recheck,
        authorize_target=_authorize_target,
        retry_limit=1,
    )
    gateway_model = GatewayModel(
        route=route,
        platform_session_factory=platform_session_factory,
        tenant_id=ctx.tenant_id,
        account_id=actor_account_id,
        employee_id=actor_employee_id,
        run_id=run_id,
        conversation_id=None,
        canvas_id=payload.canvas_ids[0] if len(payload.canvas_ids) == 1 else None,
        project_ids=propose_project_ids,
        task_id=None,
        access_scope="dashboard_propose",
        source_ids=source_ids,
        engine_pool=engine_pool,
        clock=lambda: read_clock(clock),
        inner_model_builder=inner_model_builder,
    )
    gateway_model.analysis = turn
    propose_res = await run_dashboard_propose(gateway_model, turn=turn)

    # 4. 返回真实名称前二次实时鉴权复核（防等待期间撤权或换源）
    await _recheck()
    if propose_res.model_id is not None:
        await _authorize_target(
            propose_res.model_id,
            propose_res.model_name or "",
            propose_res.provider_code or "",
            propose_res.attempt == "fallback",
        )

    # 5. 严格按白名单解码模型提案，并用确定性二维栅格算法辅助落位
    decoded_widgets: list[dto.DashboardWidget] = []
    widget_reasons: dict[str, str] = {}
    for raw_w in propose_res.output.widgets[: payload.max_widgets]:
        meta = node_meta_by_pair.get((raw_w.canvas_code, raw_w.node_code))
        if meta is None:
            continue
        vis = raw_w.visual_type
        if vis != "table" and not meta.grouped:
            vis = "table"
        if vis == "kpi" and not meta.measures:
            vis = "table"

        widget_id = f"ai_w_{len(decoded_widgets) + 1}"
        x_col = meta.field_code_to_col.get(raw_w.x_field_code) if raw_w.x_field_code else None
        y_col = meta.field_code_to_col.get(raw_w.y_field_code) if raw_w.y_field_code else None
        m_cols = [
            meta.field_code_to_col[fc]
            for fc in raw_w.measure_codes
            if fc in meta.field_code_to_col and meta.field_code_to_col[fc] in meta.measures
        ]
        m_cols = list(dict.fromkeys(m_cols))
        if not m_cols and meta.measures:
            m_cols = list(meta.measures[: (2 if vis == "scatter" else 1)])

        if vis in {"pie", "funnel"} and (not meta.dimensions or len(m_cols) != 1):
            vis = "bar" if (meta.dimensions and m_cols) else "table"
        if vis == "scatter" and len(m_cols) < 2:
            vis = "bar" if (meta.dimensions and m_cols) else "table"

        linkage_cols: list[str] = []
        for k_code in raw_w.linkage_key_codes:
            col_name = code_to_shared_key.get(k_code)
            if col_name and col_name in meta.dimensions and col_name not in linkage_cols:
                linkage_cols.append(col_name)

        chart_cfg: dict[str, JsonValue] = {}
        widget_type: dto.DashboardWidgetType
        metric_col: str | None = None
        if vis == "kpi":
            widget_type = "metric"
            metric_col = m_cols[0] if m_cols else None
        elif vis == "table":
            widget_type = "table"
        else:
            widget_type = "chart"
            chart_cfg = {"chart_type": vis}
            resolved_x = x_col if x_col in meta.dimensions else (meta.dimensions[0] if meta.dimensions else None)
            if resolved_x:
                chart_cfg["x_field"] = resolved_x
            if y_col and y_col in meta.dimensions and y_col != resolved_x and vis == "heatmap":
                chart_cfg["y_field"] = y_col
            if m_cols:
                chart_cfg["measures"] = list(m_cols)
                chart_cfg["value_field"] = m_cols[0]

        decoded_widgets.append(
            dto.DashboardWidget(
                widget_id=widget_id,
                title=raw_w.title_hint[:120],
                widget_type=widget_type,
                canvas_id=meta.canvas_id,
                node_id=meta.node_id,
                port=meta.port,
                position=dto.DashboardWidgetPosition(
                    x=0,
                    y=0,
                    w=int(raw_w.width_span),
                    h=int(raw_w.height_rows),
                ),
                linkage_keys=linkage_cols,
                metric_column=metric_col,
                chart_config=chart_cfg,
            )
        )
        widget_reasons[widget_id] = raw_w.reason

    if not decoded_widgets:
        raise AppError(
            ErrorCode.AI_UNAVAILABLE,
            "核准模型未引用任何有效的已授权画布节点，提案已拒绝，请重试或手工添加组件",
            detail={"reason": "dashboard_propose_invalid_output"},
        )

    packed_widgets = pack_dashboard_widgets(decoded_widgets, columns=12)

    decoded_filters: list[dto.DashboardGlobalFilter] = []
    seen_filter_keys: set[tuple[str, str]] = set()
    for raw_flt in propose_res.output.global_filters[:8]:
        if raw_flt.shared_param_code and raw_flt.shared_param_code in code_to_shared_param:
            pname, pkind_raw, target_cids = code_to_shared_param[raw_flt.shared_param_code]
            pkind_typed: dto.FilterKind = (
                "department" if pkind_raw == "department" else ("number" if pkind_raw == "number" else "dimension")
            )
            if (pname, pkind_typed) in seen_filter_keys:
                continue
            seen_filter_keys.add((pname, pkind_typed))
            decoded_filters.append(
                dto.DashboardGlobalFilter(
                    filter_id=f"flt_{len(decoded_filters) + 1}",
                    label=raw_flt.label_hint[:80],
                    kind=pkind_typed,
                    parameter_name=pname,
                    bindings=[dto.DashboardFilterBinding(canvas_id=cid, parameter_name=pname) for cid in target_cids],
                )
            )
        elif raw_flt.canvas_code and raw_flt.param_code:
            pair = param_meta_by_pair.get((raw_flt.canvas_code, raw_flt.param_code))
            if pair is None:
                continue
            target_cid, param_obj = pair
            if (param_obj.name, param_obj.kind) in seen_filter_keys:
                continue
            seen_filter_keys.add((param_obj.name, param_obj.kind))
            decoded_filters.append(
                dto.DashboardGlobalFilter(
                    filter_id=f"flt_{len(decoded_filters) + 1}",
                    label=raw_flt.label_hint[:80],
                    kind=param_obj.kind,
                    parameter_name=param_obj.name,
                    bindings=[dto.DashboardFilterBinding(canvas_id=target_cid, parameter_name=param_obj.name)],
                )
            )

    primary_canvas_name = source_summaries[0].canvas_name
    suggested_name = (
        propose_res.output.suggested_title_theme[:80]
        if propose_res.output.suggested_title_theme
        else f"{primary_canvas_name} · 综合分析看板"[:80]
    )
    return dto.DashboardProposalResponse(
        auto_saved=False,
        suggested_name=suggested_name,
        suggested_description=propose_res.output.rationale[:255],
        rationale=propose_res.output.rationale,
        layout=dto.DashboardLayout(columns=12, widgets=packed_widgets),
        global_filters=decoded_filters,
        widget_reasons=widget_reasons,
        sources=source_summaries,
        model_name=propose_res.model_name,
        provider_code=propose_res.provider_code,
        attempt=propose_res.attempt,
        effective_model_access_level=propose_res.effective_model_access_level,
        input_tokens=propose_res.input_tokens,
        output_tokens=propose_res.output_tokens,
        cost_cny=f"{propose_res.cost_cny:.6f}",
        latency_ms=propose_res.latency_ms,
    )


__all__ = [
    "create_dashboard",
    "delete_dashboard",
    "get_dashboard",
    "list_dashboards",
    "pack_dashboard_widgets",
    "propose_dashboard",
    "query_dashboard_data",
    "update_dashboard",
]
