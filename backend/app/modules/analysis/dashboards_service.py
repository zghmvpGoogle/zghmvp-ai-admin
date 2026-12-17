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

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from uuid import UUID, uuid4

import polars as pl
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import TenantAuditAction, TenantContext, write_tenant_audit
from app.auth.analysis_access import (
    EffectiveDatasetAccess,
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
from app.auth.authorization import align_read_grants_to_snapshot
from app.auth.guard import UtcClock, enter_tenant_write_guard, read_clock
from app.auth.permissions import (
    ANALYSIS_CANVAS_EXECUTE,
    ANALYSIS_CANVAS_MANAGE,
    ANALYSIS_CANVAS_READ,
    ANALYSIS_DATASET_READ,
)
from app.auth.tenant_audit import TenantAuditActorType, TenantAuditOutcome
from app.core.errors import AppError, ErrorCode
from app.core.secret_box import SecretBox
from app.core.settings import Settings
from app.db.tenant.analysis import AnalysisCanvas, AnalysisDashboard, AnalysisDataset, AnalysisShareAssetType
from app.engine.analytics.nodes import DatasetNode, ExcelNode, FilterNode, Scalar, SplitNode
from app.engine.analytics.plan import Parameter, Plan
from app.modules.analysis import export_service, scope_verify
from app.modules.analysis import phase2_deliverables_schemas as dto
from app.modules.analysis.validation import (
    canvas_access,
    has_permission,
    require_permission,
    stored_plan,
)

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
    linkage_filters: Mapping[str, Scalar] | None = None,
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
    if raw_filters and not caps.can_interact:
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

        # Q41 组件联动过滤：仅在目标组件自身获准输出列与声明 linkage_keys 交集上使用 Polars 表达式过滤
        final_frame = visible_frame
        if linkage_filters and widget.widget_id != source_widget_id and widget.linkage_keys:
            filter_exprs = [
                pl.col(link_col).cast(pl.String) == str(linkage_filters[link_col])
                for link_col in widget.linkage_keys
                if link_col in linkage_filters and link_col in final_frame.columns
            ]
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


__all__ = [
    "create_dashboard",
    "delete_dashboard",
    "get_dashboard",
    "list_dashboards",
    "query_dashboard_data",
    "update_dashboard",
]
