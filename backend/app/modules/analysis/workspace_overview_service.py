"""独立租户工作台概览聚合服务（Q51 / BL-032A）。

不注册为 AI 工具：工作台概览聚合服务面向登录后独立租户工作台首页（/workspace），
在单次只读快照内严格复用与列表接口一致的批量授权判定与依赖校验逻辑，绝不越权计数或泄漏无权资产。
"""

from __future__ import annotations

import logging
from datetime import datetime
from uuid import UUID

import sqlalchemy as sa
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import TenantContext
from app.auth.analysis_access import (
    evaluate_dataset_access,
    evaluate_projects_access,
    list_accessible_project_ids,
    load_employee_department_sets,
)
from app.auth.authorization import align_read_grants_to_snapshot
from app.auth.guard import UtcClock, read_clock
from app.auth.object_access import check_object_access
from app.auth.permissions import (
    AI_ASSISTANT_USE,
    ANALYSIS_CANVAS_MANAGE,
    ANALYSIS_CANVAS_READ,
    ANALYSIS_DATASET_MANAGE,
    ANALYSIS_DATASET_READ,
)
from app.db.platform.auth_sessions import SessionType
from app.db.tenant.analysis import (
    AnalysisCanvas,
    AnalysisDataset,
    AnalysisDatasetPolicy,
    AnalysisDerivedSnapshot,
    AnalysisFileBatch,
    AnalysisProject,
    AnalysisProjectStatus,
    AnalysisReport,
    AnalysisReportMode,
)
from app.modules.analysis import phase2_deliverables_schemas as dto
from app.modules.analysis import reports_service
from app.modules.analysis.dataset_meta import readable, visible_fields_for_definition
from app.modules.analysis.schemas import DatasetDefinition
from app.modules.analysis.validation import (
    DATASET_OBJECT,
    all_columns_for_definition,
    authorized_canvas_dependencies_batch,
    canvases_access_batch,
    has_permission,
)
from app.tasks.dispatch import TaskStatus, list_my_tasks

logger = logging.getLogger(__name__)

_OVERVIEW_ITEM_LIMIT = 6


async def get_tenant_workspace_overview(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    clock: UtcClock,
) -> dto.TenantWorkspaceOverviewResponse:
    """按当前用户实时权限聚合工作台概览：最近画布、项目、数据更新动态、进行中后台任务与最新报告。"""
    now = read_clock(clock)
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)

    is_member_human = not ctx.is_support_session and not ctx.is_service_account and ctx.employee_id is not None

    can_use_ai = is_member_human and has_permission(ctx, AI_ASSISTANT_USE)
    can_read_canvas = is_member_human and has_permission(ctx, ANALYSIS_CANVAS_READ)
    can_create_canvas = is_member_human and has_permission(ctx, ANALYSIS_CANVAS_MANAGE)
    can_read_datasets = is_member_human and has_permission(ctx, ANALYSIS_DATASET_READ)
    can_create_dataset = is_member_human and has_permission(ctx, ANALYSIS_DATASET_MANAGE)
    can_read_reports = can_read_canvas
    can_read_dashboards = can_read_canvas
    can_read_tasks = is_member_human and ctx.account_id is not None

    capabilities = dto.WorkspaceOverviewCapabilities(
        can_use_ai=can_use_ai,
        can_read_canvas=can_read_canvas,
        can_create_canvas=can_create_canvas,
        can_read_datasets=can_read_datasets,
        can_create_dataset=can_create_dataset,
        can_read_reports=can_read_reports,
        can_read_dashboards=can_read_dashboards,
        can_read_tasks=can_read_tasks,
    )

    dept_sets: tuple[set[UUID], set[UUID]] = (
        await load_employee_department_sets(db, employee_id=ctx.employee_id)
        if (can_read_canvas or can_read_datasets)
        else (set(), set())
    )

    project_name_by_id: dict[UUID, str] = {}
    proj_access_map = {}
    visible_projects: list[tuple[AnalysisProject, str]] = []

    if can_read_canvas or can_read_datasets:
        accessible_project_ids = await list_accessible_project_ids(db, ctx=ctx, department_sets=dept_sets)
        if accessible_project_ids:
            proj_rows = list(
                (
                    await db.scalars(
                        sa.select(AnalysisProject)
                        .where(AnalysisProject.id.in_(accessible_project_ids))
                        .order_by(AnalysisProject.updated_at.desc(), AnalysisProject.id.asc())
                    )
                ).all()
            )
            proj_access_map = await evaluate_projects_access(
                db,
                ctx=ctx,
                project_ids={p.id for p in proj_rows},
                department_sets=dept_sets,
            )
            for proj in proj_rows:
                access = proj_access_map.get(proj.id)
                if access is None or not access.can_read:
                    continue
                project_name_by_id[proj.id] = proj.name
                visible_projects.append((proj, access.role or "viewer"))

    project_items: list[dto.WorkspaceOverviewProjectItem] = []
    canvas_count_by_project: dict[UUID, int] = {}
    authorized_canvas_count = 0
    recent_canvases: list[dto.WorkspaceOverviewCanvasItem] = []

    if can_read_canvas:
        canvas_rows = list(
            (
                await db.scalars(
                    sa.select(AnalysisCanvas).order_by(AnalysisCanvas.updated_at.desc(), AnalysisCanvas.id.asc())
                )
            ).all()
        )
        if canvas_rows:
            # 严格复用与 service.canvases 相同的批量画布访问判定 + 依赖来源批量授权校验
            canvas_access_map = await canvases_access_batch(
                ctx,
                db,
                canvas_rows,
                department_sets=dept_sets,
                prefetched_projects=proj_access_map,
            )
            readable_rows = [row for row in canvas_rows if canvas_access_map[row.id].can_view]
            authorized_ids = await authorized_canvas_dependencies_batch(
                ctx,
                db,
                [(row.id, row.dataset_ids, row.project_id) for row in readable_rows],
                department_sets=dept_sets,
            )
            visible_canvas_rows = [row for row in readable_rows if row.id in authorized_ids]
            authorized_canvas_count = len(visible_canvas_rows)
            for canvas in visible_canvas_rows:
                if canvas.project_id is not None:
                    canvas_count_by_project[canvas.project_id] = canvas_count_by_project.get(canvas.project_id, 0) + 1
            for canvas in visible_canvas_rows[:_OVERVIEW_ITEM_LIMIT]:
                c_access = canvas_access_map[canvas.id]
                recent_canvases.append(
                    dto.WorkspaceOverviewCanvasItem(
                        id=canvas.id,
                        name=canvas.name,
                        project_id=canvas.project_id,
                        project_name=project_name_by_id.get(canvas.project_id) if canvas.project_id else None,
                        version=canvas.version,
                        is_recipe=bool(canvas.is_recipe),
                        can_edit=c_access.can_edit and can_create_canvas,
                        updated_at=canvas.updated_at,
                    )
                )

        for proj, role_label in visible_projects[:_OVERVIEW_ITEM_LIMIT]:
            project_items.append(
                dto.WorkspaceOverviewProjectItem(
                    id=proj.id,
                    name=proj.name,
                    description=proj.description,
                    archived=proj.status == AnalysisProjectStatus.ARCHIVED.value,
                    my_role=role_label,
                    canvas_count=canvas_count_by_project.get(proj.id, 0),
                    updated_at=proj.updated_at,
                )
            )
        authorized_project_count = len(visible_projects)
    else:
        authorized_project_count = 0

    authorized_dataset_count = 0
    recent_data_updates: list[dto.WorkspaceOverviewDataUpdateItem] = []
    if can_read_datasets:
        ds_rows = list(
            (
                await db.scalars(
                    sa.select(AnalysisDataset).order_by(AnalysisDataset.version.desc(), AnalysisDataset.id.asc())
                )
            ).all()
        )
        all_ds_ids = [row.id for row in ds_rows]
        policies_by_dataset: dict[UUID, list[AnalysisDatasetPolicy]] = {did: [] for did in all_ds_ids}
        latest_update_by_dataset: dict[UUID, datetime] = {}
        if all_ds_ids:
            policy_rows = (
                await db.scalars(
                    sa.select(AnalysisDatasetPolicy).where(AnalysisDatasetPolicy.dataset_id.in_(all_ds_ids))
                )
            ).all()
            for pol in policy_rows:
                policies_by_dataset.setdefault(pol.dataset_id, []).append(pol)
            file_ts_rows = (
                await db.execute(
                    sa.select(
                        AnalysisFileBatch.dataset_id,
                        sa.func.max(AnalysisFileBatch.created_at),
                    )
                    .where(AnalysisFileBatch.dataset_id.in_(all_ds_ids))
                    .group_by(AnalysisFileBatch.dataset_id)
                )
            ).all()
            latest_update_by_dataset = {
                ds_id_val: max_ts for ds_id_val, max_ts in file_ts_rows if isinstance(max_ts, datetime)
            }
            derived_ts_rows = (
                await db.execute(
                    sa.select(
                        AnalysisDerivedSnapshot.dataset_id,
                        sa.func.max(AnalysisDerivedSnapshot.created_at),
                    )
                    .where(AnalysisDerivedSnapshot.dataset_id.in_(all_ds_ids))
                    .group_by(AnalysisDerivedSnapshot.dataset_id)
                )
            ).all()
            for ds_id_val, max_ts in derived_ts_rows:
                if isinstance(max_ts, datetime):
                    prev_ts = latest_update_by_dataset.get(ds_id_val)
                    if prev_ts is None or max_ts > prev_ts:
                        latest_update_by_dataset[ds_id_val] = max_ts

        authorized_dataset_candidates: list[dto.WorkspaceOverviewDataUpdateItem] = []
        for ds in ds_rows:
            try:
                definition = DatasetDefinition.model_validate(ds.definition)
            except ValidationError:
                logger.warning("工作台概览跳过定义损坏的数据集：dataset_id=%s", ds.id)
                continue
            all_cols = all_columns_for_definition(definition)
            policy_access = await evaluate_dataset_access(
                db,
                ctx=ctx,
                dataset=ds,
                target_project_id=None,
                required_operation="read",
                all_columns=all_cols,
                department_sets=dept_sets,
                prefetched_policies=policies_by_dataset.get(ds.id, ()),
            )
            if not policy_access.allowed:
                continue
            if policy_access.uses_legacy_object_grants:
                legacy_access = await check_object_access(
                    db,
                    ctx=ctx,
                    object_type=DATASET_OBJECT,
                    object_id=ds.id,
                    owner_employee_id=ds.owner_employee_id,
                    manage_permission=ANALYSIS_DATASET_MANAGE,
                )
                if not legacy_access.can_read:
                    continue
            if not readable(ctx, definition, policy_access=policy_access):
                continue
            visible_fields = visible_fields_for_definition(definition, policy_access=policy_access)
            if not visible_fields:
                continue
            authorized_dataset_count += 1
            input_ver: int | None = None
            if definition.file is not None:
                input_ver = definition.file.input_version
            elif definition.derived is not None:
                input_ver = definition.derived.snapshot_version
            ds_updated_at = latest_update_by_dataset.get(ds.id)
            authorized_dataset_candidates.append(
                dto.WorkspaceOverviewDataUpdateItem(
                    dataset_id=ds.id,
                    name=ds.name,
                    kind=definition.kind,
                    version=ds.version,
                    input_version=input_ver,
                    project_id=ds.project_id,
                    project_name=project_name_by_id.get(ds.project_id) if ds.project_id else None,
                    updated_at=ds_updated_at if isinstance(ds_updated_at, datetime) else None,
                )
            )
        authorized_dataset_candidates.sort(
            key=lambda item: (
                item.updated_at is not None,
                item.updated_at.timestamp() if item.updated_at is not None else 0.0,
                item.version,
            ),
            reverse=True,
        )
        recent_data_updates = authorized_dataset_candidates[:_OVERVIEW_ITEM_LIMIT]

    authorized_report_count = 0
    recent_reports: list[dto.WorkspaceOverviewReportItem] = []
    if can_read_reports:
        report_rows = list(
            (
                await db.scalars(
                    sa.select(AnalysisReport).order_by(AnalysisReport.updated_at.desc(), AnalysisReport.id.asc())
                )
            ).all()
        )
        caps_map = await reports_service.evaluate_reports_capabilities_batch(ctx, db, report_rows)
        for rep in report_rows:
            caps = caps_map[rep.id]
            if not caps.can_view:
                continue
            authorized_report_count += 1
            if len(recent_reports) < _OVERVIEW_ITEM_LIMIT:
                recent_reports.append(
                    dto.WorkspaceOverviewReportItem(
                        id=rep.id,
                        title=rep.title,
                        mode=AnalysisReportMode(rep.mode),
                        project_id=rep.project_id,
                        project_name=project_name_by_id.get(rep.project_id) if rep.project_id else None,
                        latest_published_version=rep.latest_published_version,
                        can_edit=caps.can_edit,
                        updated_at=rep.updated_at,
                    )
                )

    active_tasks: list[dto.WorkspaceOverviewTaskItem] = []
    active_task_count = 0
    if can_read_tasks and ctx.account_id is not None:
        running_records, running_total = await list_my_tasks(
            platform,
            session_type=SessionType.TENANT,
            account_id=ctx.account_id,
            tenant_id=ctx.tenant_id,
            status=TaskStatus.RUNNING,
            kind=None,
            page=1,
            page_size=_OVERVIEW_ITEM_LIMIT,
        )
        queued_records, queued_total = await list_my_tasks(
            platform,
            session_type=SessionType.TENANT,
            account_id=ctx.account_id,
            tenant_id=ctx.tenant_id,
            status=TaskStatus.QUEUED,
            kind=None,
            page=1,
            page_size=_OVERVIEW_ITEM_LIMIT,
        )
        active_task_count = int(running_total) + int(queued_total)
        combined = sorted(
            [*running_records, *queued_records],
            key=lambda item: item.started_at or item.created_at,
            reverse=True,
        )[:_OVERVIEW_ITEM_LIMIT]
        active_tasks = [
            dto.WorkspaceOverviewTaskItem(
                id=rec.task_id,
                task_type=rec.kind,
                title=rec.title,
                status=rec.status.value,
                progress_percent=rec.progress_percent,
                created_at=rec.created_at,
                updated_at=rec.started_at or rec.created_at,
            )
            for rec in combined
        ]

    if db.in_transaction():
        await db.rollback()

    return dto.TenantWorkspaceOverviewResponse(
        generated_at=now,
        capabilities=capabilities,
        summary_counts=dto.WorkspaceOverviewSummaryCounts(
            canvas_count=authorized_canvas_count,
            project_count=authorized_project_count,
            dataset_count=authorized_dataset_count,
            report_count=authorized_report_count,
            active_task_count=active_task_count,
        ),
        recent_canvases=recent_canvases,
        projects=project_items,
        recent_data_updates=recent_data_updates,
        active_tasks=active_tasks,
        recent_reports=recent_reports,
    )


__all__ = ["get_tenant_workspace_overview"]
