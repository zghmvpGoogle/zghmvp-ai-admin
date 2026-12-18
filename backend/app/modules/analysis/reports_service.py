"""动态分析报告与不可变静态发布快照服务（Q42 / Q43 / Q48 / #339，ADR 0004 / ADR 0024）。

不注册为 AI 工具：报告持久化写入、静态发布冻结与可复核快照导出涉及批量数据交付与实时权限复核，仅由显式接口调用。
核心安全与业务不变量：
1. 项目内报告按项目角色隔离（非成员 404，编辑/发布需 can_edit_assets 且未归档）；独立报告仅创建者或
   ANALYSIS_CANVAS_MANAGE 可读写/编辑；排障会话与服务账号一律拒绝访问；
2. 动态模式（render_dynamic_report）逐块按查看者实时权限执行画布节点，返回最新数值、口径与来源版本，无权块
   仅返回 status='denied' 且绝不泄露数值或内部细节；
3. 静态发布（publish_static_report）严格禁止含未持久化临时 ExcelNode（422 temp_excel_not_publishable）或未保护
   涉人明细（403）的画布发布；按 run ∩ export 与子图 code/combine 实时权限计算，冻结内容、指标口径、画布版本、
   数据集/输入批次版本、规则版本与权限范围证据写入不可变 AnalysisReportSnapshot 并记审计；
4. 零漂移：静态快照发布后，源数据追加批次、改值、规则升级或画布变更，读取该 publish_version 始终原样不变；
5. 撤权即阻断：读取或导出（HTML/Markdown/JSON）任何静态快照前，强制逐来源复核当前查看者的报告读权、项目读权、
   来源 run（导出为 run ∩ export）+ code/combine 授权、字段策略未降权、行级范围未收窄与组织匹配范围未收窄；
   任一项撤权/降权/收窄立即返回 403 PERMISSION_DENIED，绝不交付旧快照内容。
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import math
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import polars as pl
import sqlalchemy as sa
from fastapi import Request
from fastapi.responses import Response
from pydantic import JsonValue
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import UploadFile as StarletteUploadFile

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
from app.auth.field_policy import FieldPolicyLevel, is_field_level_at_least
from app.auth.guard import UtcClock, enter_tenant_write_guard, read_clock
from app.auth.permissions import (
    ANALYSIS_CANVAS_EXECUTE,
    ANALYSIS_CANVAS_MANAGE,
    ANALYSIS_CANVAS_READ,
    ANALYSIS_DATASET_READ,
)
from app.auth.tenant_audit import TenantAuditActorType, TenantAuditOutcome
from app.core.config_store import get_active_config_store
from app.core.errors import AppError, ErrorCode
from app.core.secret_box import SecretBox
from app.core.settings import FileDeliveryMode, Settings
from app.db.tenant.analysis import (
    AnalysisAutonomousTask,
    AnalysisCanvas,
    AnalysisCanvasVersion,
    AnalysisDataset,
    AnalysisReport,
    AnalysisReportMode,
    AnalysisReportSnapshot,
    AnalysisRuleSet,
    AnalysisRuleVersion,
    AnalysisShareAssetType,
)
from app.db.tenant.employees import Employee, EmployeeType
from app.db.tenant.files import FileStatus
from app.engine.analytics.nodes import DatasetNode, ExcelNode, FilterNode, Scalar, SortNode, SplitNode
from app.engine.analytics.plan import Parameter, Plan, State, digest
from app.modules.analysis import export_formats, export_service, report_assets, scope_verify
from app.modules.analysis import phase2_deliverables_schemas as dto
from app.modules.analysis import phase3_autonomous_schemas as p3a
from app.modules.analysis.org_match_service import capture_org_match_scope
from app.modules.analysis.validation import (
    all_columns_for_definition,
    analysis_limits,
    authorized_dependencies,
    canvas_access,
    has_permission,
    require_permission,
    stored_plan,
)
from app.modules.analysis.versions_service import (
    extract_rule_versions_from_definition,
    parse_rule_versions_map,
)
from app.modules.files import service as files_service


async def _iter_upload_chunks(upload: StarletteUploadFile, chunk_size: int = 65536) -> AsyncIterator[bytes]:
    while True:
        chunk = await upload.read(chunk_size)
        if not chunk:
            break
        yield chunk


_DENIED_BLOCK_MESSAGE = "当前账号无权查看该报告块引用的数据或结果未完成涉人保护"
_ERROR_BLOCK_MESSAGE = "该报告块实时计算未能完成，请检查参数或关联画布配置"


def _require_report_employee(ctx: TenantContext) -> tuple[UUID, UUID]:
    """确保分析报告仅由本租户人类员工访问，阻断排障会话与服务账号。"""
    if ctx.is_support_session or ctx.is_service_account or ctx.employee_id is None:
        raise AppError(ErrorCode.PERMISSION_DENIED, "分析报告仅供本租户员工使用")
    account_id = ctx.require_human_account_id("分析报告仅供员工使用")
    return account_id, ctx.employee_id


async def _verify_employee_account_binding(
    db: AsyncSession,
    *,
    account_id: UUID,
    employee_id: UUID,
) -> None:
    """核验发布人平台账号与本租户有效员工档案绑定一致，杜绝身份错配。"""
    matched = await db.scalar(
        sa.select(Employee.id).where(
            Employee.id == employee_id,
            Employee.account_id == account_id,
            Employee.employee_type == EmployeeType.MEMBER.value,
        )
    )
    if matched is None:
        raise AppError(ErrorCode.PERMISSION_DENIED, "当前账号与发布员工身份不一致，禁止发布静态报告")


def _extract_report_canvas_ids(blocks: list[dto.ReportBlock]) -> list[str]:
    seen: dict[str, None] = {}
    for block in blocks:
        if block.canvas_id is not None:
            seen.setdefault(str(block.canvas_id), None)
    return list(seen.keys())


async def evaluate_reports_capabilities_batch(
    ctx: TenantContext,
    db: AsyncSession,
    rows: Sequence[AnalysisReport],
) -> dict[UUID, AssetCapabilities]:
    """批量判定分析报告细粒度访问能力。

    BL-056 / ADR 0027：独立私有报告仅所有者与显式内部分享可访问，普通全局管理码不得绕过。
    """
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
            if is_owner:
                base = AssetCapabilities(
                    can_view=True,
                    can_interact=True,
                    can_run=True,
                    can_edit=has_manage,
                    can_export=True,
                    can_reshare=has_manage,
                    is_owner=True,
                    via_manage_permission=False,
                    via_project_role=False,
                    via_internal_share=False,
                )
            else:
                base = DENIED_ASSET_CAPABILITIES
        base_by_id[row.id] = base
        archived_by_id[row.id] = archived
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
            asset_type=AnalysisShareAssetType.REPORT,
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


async def evaluate_report_capabilities(
    ctx: TenantContext,
    db: AsyncSession,
    row: AnalysisReport,
) -> AssetCapabilities:
    res = await evaluate_reports_capabilities_batch(ctx, db, (row,))
    return res[row.id]


async def _evaluate_report_access(
    ctx: TenantContext,
    db: AsyncSession,
    row: AnalysisReport,
) -> tuple[bool, bool]:
    """返回当前用户对单份报告的 (can_read, can_edit)。"""
    caps = await evaluate_report_capabilities(ctx, db, row)
    return caps.can_view, caps.can_edit


def _to_report_item(row: AnalysisReport, *, caps: AssetCapabilities) -> dto.ReportItem:
    blocks = [dto.ReportBlock.model_validate(item) for item in (row.blocks_json or [])]
    canvas_uuids: list[UUID] = []
    for raw_cid in row.canvas_ids or []:
        try:
            canvas_uuids.append(UUID(str(raw_cid)))
        except ValueError:
            continue
    return dto.ReportItem(
        id=row.id,
        project_id=row.project_id,
        title=row.title,
        description=row.description,
        mode=AnalysisReportMode(row.mode),
        blocks=blocks,
        canvas_ids=canvas_uuids,
        latest_published_version=row.latest_published_version,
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


async def _validate_report_block_references(
    ctx: TenantContext,
    db: AsyncSession,
    blocks: list[dto.ReportBlock],
) -> None:
    """校验报告块引用的画布存在、当前编辑者可读且目标节点端口合法。"""
    canvas_cache: dict[UUID, Plan] = {}
    for block in blocks:
        if block.canvas_id is None:
            continue
        plan = canvas_cache.get(block.canvas_id)
        if plan is None:
            canvas = await db.get(AnalysisCanvas, block.canvas_id)
            if canvas is None or not (await canvas_access(ctx, db, canvas)).can_view:
                raise AppError(
                    ErrorCode.VALIDATION_FAILED,
                    "分析报告引用了不存在或当前无权访问的画布",
                    detail={"block_id": block.block_id, "canvas_id": str(block.canvas_id)},
                )
            plan = stored_plan(canvas)
            canvas_cache[block.canvas_id] = plan

        if block.node_id is not None:
            target_node = next((node for node in plan.nodes if node.id == block.node_id), None)
            if target_node is None or block.port not in {p.name for p in target_node.info.outputs}:
                raise AppError(
                    ErrorCode.VALIDATION_FAILED,
                    "分析报告块引用的节点或输出端口不存在于目标画布中",
                    detail={
                        "block_id": block.block_id,
                        "canvas_id": str(block.canvas_id),
                        "node_id": block.node_id,
                        "port": block.port,
                    },
                )


def _detect_parameter_kind_conflicts(
    canvas_params_by_id: Mapping[UUID, tuple[str, list[Parameter]]],
) -> dict[str, list[dict[str, str]]]:
    """检测多画布报告中同名参数声明了不同 ParameterKind 的类型冲突。"""
    entries_by_name: dict[str, list[dict[str, str]]] = {}
    kinds_by_name: dict[str, set[str]] = {}
    for cid, (cname, params) in canvas_params_by_id.items():
        for param in params:
            kinds_by_name.setdefault(param.name, set()).add(param.kind)
            entries_by_name.setdefault(param.name, []).append(
                {"canvas_id": str(cid), "canvas_name": cname, "kind": param.kind}
            )
    return {name: entries_by_name[name] for name, kinds in kinds_by_name.items() if len(kinds) > 1}


def _assert_no_conflicting_runtime_parameters(
    *,
    runtime_values: Mapping[str, Scalar],
    conflicts: Mapping[str, list[dict[str, str]]],
) -> None:
    """当多画布对同一参数名声明不同类型时，禁止通过顶层共享 parameter_values 传值，防止静默类型错配。"""
    for name in sorted(runtime_values):
        if name in conflicts:
            conflict_payload: list[JsonValue] = [{str(k): str(v) for k, v in item.items()} for item in conflicts[name]]
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                f"报告引用的多张画布对参数「{name}」声明了不同类型，请勿通过报告级共享参数传值，请改为在各内容块内分别设置块级参数",
                detail={"parameter": name, "conflicts": conflict_payload},
            )


def _validate_block_parameter_types(
    parameters_declared: list[Parameter],
    merged_values: Mapping[str, Scalar],
    *,
    canvas_name: str,
    block_id: str,
) -> None:
    """按画布声明的 ParameterKind 强校验该块最终生效的参数类型。"""
    kind_by_name = {p.name: p.kind for p in parameters_declared}
    for name, value in merged_values.items():
        kind = kind_by_name.get(name)
        if kind is None:
            continue
        if kind == "number":
            if isinstance(value, bool) or not isinstance(value, int | float):
                raise AppError(
                    ErrorCode.VALIDATION_FAILED,
                    f"内容块「{block_id}」（画布「{canvas_name}」）的参数「{name}」需要数字类型",
                    detail={"block_id": block_id, "parameter": name, "expected_kind": kind},
                )
        elif not isinstance(value, str):
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                f"内容块「{block_id}」（画布「{canvas_name}」）的参数「{name}」需要文本类型",
                detail={"block_id": block_id, "parameter": name, "expected_kind": kind},
            )


def _select_block_parameters(
    sub_plan: Plan,
    parameters_declared: list[Parameter],
    block_defaults: Mapping[str, Scalar],
    runtime_values: Mapping[str, Scalar],
) -> dict[str, Scalar]:
    declared_names = {p.name for p in parameters_declared}
    used_names = {
        node.config.parameter
        for node in sub_plan.nodes
        if isinstance(node, FilterNode | SplitNode) and node.config.parameter
    }
    target_names = declared_names & used_names
    if not target_names:
        return {}
    merged: dict[str, Scalar] = {}
    for name in target_names:
        if name in runtime_values:
            merged[name] = runtime_values[name]
        elif name in block_defaults:
            merged[name] = block_defaults[name]
    return merged


def _render_unbound_ai_conclusion_block(block: dto.ReportBlock) -> dto.RenderedReportBlock:
    """将未绑定画布节点的 AI 结论块隔离为 unverified，绝不伪装成已验证 status='ok'。"""
    notice = (
        dto.UNBOUND_LEGACY_NEEDS_BINDING_MESSAGE
        if dto.ai_conclusion_requires_binding(block)
        else dto.UNBOUND_AI_CONCLUSION_MESSAGE
    )
    return dto.RenderedReportBlock(
        block_id=block.block_id,
        block_type=block.block_type,
        title=block.title,
        status="unverified",
        content=block.content,
        conclusion_category=block.conclusion_category,
        evidence_note=block.evidence_note,
        metric_definition={
            "conclusion_evidence": {
                "authoring_mode": "manual_unbound",
                "verified_by_engine": False,
                "notice": notice,
            }
        },
        message=notice,
    )


def _build_executed_report_block(
    *,
    block: dto.ReportBlock,
    task: _PreparedReportBlockTask,
    run_id: UUID,
    target_state: State,
    visible_frame: pl.DataFrame,
) -> dto.RenderedReportBlock:
    """统一构造画布数据块与已绑定 AI 结论块的渲染/冻结结果（动态、静态与自动报告共用）。"""
    assert block.node_id is not None
    suppressed = bool(target_state.hidden)
    columns_map = {col: str(dtype) for col, dtype in visible_frame.schema.items()}
    result_sha256, metric_summary = export_service.compute_canonical_result_digest(
        visible_frame,
        suppressed=suppressed,
        order_sensitive=task.order_sensitive,
    )
    metric_definition: dict[str, Any] = {
        "columns": columns_map,
        "dimensions": list(target_state.view.dimensions),
        "measures": sorted(target_state.view.measures),
        "suppressed": suppressed,
        "metric_column": block.metric_column,
        "metric_summary": {} if suppressed else metric_summary,
    }
    message: str | None = "触发小样本保护，结果已按规范隐藏" if suppressed else None
    if block.block_type == "ai_conclusion":
        metric_definition["conclusion_evidence"] = {
            "authoring_mode": "manual_with_bound_node",
            "verified_by_engine": False,
            "notice": dto.BOUND_AI_CONCLUSION_MANUAL_NOTICE,
            "run_id": str(run_id),
            "canvas_id": str(task.canvas_id),
            "canvas_version": task.canvas_version,
            "node_id": block.node_id,
            "port": block.port,
            "parameter_values": dict(task.parameter_values),
            "result_sha256": result_sha256,
            "row_count": 0 if suppressed else visible_frame.height,
            "suppressed": suppressed,
        }
        if not suppressed:
            message = dto.BOUND_AI_CONCLUSION_MANUAL_NOTICE

    return dto.RenderedReportBlock(
        block_id=block.block_id,
        block_type=block.block_type,
        title=block.title,
        status="suppressed" if suppressed else "ok",
        content=block.content,
        conclusion_category=block.conclusion_category,
        evidence_note=block.evidence_note,
        canvas_id=task.canvas_id,
        canvas_version=task.canvas_version,
        node_id=block.node_id,
        port=block.port,
        trace_link=_trace_link(task.canvas_id, block.node_id, block.port),
        columns=columns_map,
        rows=[] if suppressed else _frame_to_rows(visible_frame),
        row_count=0 if suppressed else visible_frame.height,
        suppressed=suppressed,
        result_sha256=result_sha256,
        metric_definition=metric_definition,
        source_versions=task.source_versions,
        chart_config=dict(block.chart_config),
        message=message,
    )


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


def _frame_to_rows(frame: pl.DataFrame) -> list[dict[str, Scalar | None]]:
    if frame.is_empty():
        return []
    cols = list(frame.columns)
    text_dates = frame.with_columns(pl.col(pl.Date, pl.Datetime).cast(pl.String))
    return [{col: _safe_scalar(row.get(col)) for col in cols} for row in text_dates.to_dicts()]


def _trace_link(canvas_id: UUID, node_id: str, port: str) -> str:
    return f"/analysis/canvases/{canvas_id}?node={node_id}&port={port}"


def _denied_block(block: dto.ReportBlock) -> dto.RenderedReportBlock:
    """无权块返回安全占位，不泄露数值、行数、列名、画布版本或结论正文。"""
    return dto.RenderedReportBlock(
        block_id=block.block_id,
        block_type=block.block_type,
        title=block.title,
        status="denied",
        content=None,
        conclusion_category=block.conclusion_category if block.block_type == "ai_conclusion" else None,
        evidence_note=None,
        canvas_id=block.canvas_id,
        canvas_version=None,
        node_id=block.node_id,
        port=block.port if block.canvas_id is not None else None,
        trace_link=None,
        columns={},
        rows=[],
        row_count=0,
        suppressed=False,
        result_sha256=None,
        metric_definition={},
        source_versions=[],
        chart_config={},
        message=_DENIED_BLOCK_MESSAGE,
    )


def _error_block(block: dto.ReportBlock) -> dto.RenderedReportBlock:
    return dto.RenderedReportBlock(
        block_id=block.block_id,
        block_type=block.block_type,
        title=block.title,
        status="error",
        content=None,
        conclusion_category=block.conclusion_category if block.block_type == "ai_conclusion" else None,
        evidence_note=None,
        canvas_id=block.canvas_id,
        canvas_version=None,
        node_id=block.node_id,
        port=block.port if block.canvas_id is not None else None,
        trace_link=None,
        columns={},
        rows=[],
        row_count=0,
        suppressed=False,
        result_sha256=None,
        metric_definition={},
        source_versions=[],
        chart_config={},
        message=_ERROR_BLOCK_MESSAGE,
    )


async def list_reports(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    project_id: UUID | None = None,
    standalone_only: bool = False,
) -> dto.ReportList:
    """列出当前用户有权查看的动态与静态分析报告。"""
    _require_report_employee(ctx)
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)
    require_permission(ctx, ANALYSIS_CANVAS_READ)

    if project_id is not None and standalone_only:
        raise AppError(ErrorCode.VALIDATION_FAILED, "不能同时按项目与独立分析筛选分析报告")
    if project_id is not None:
        proj = await evaluate_project_access(db, ctx=ctx, project_id=project_id)
        if not proj.can_read:
            raise AppError(ErrorCode.NOT_FOUND, "分析项目不存在")

    stmt = sa.select(AnalysisReport).order_by(AnalysisReport.updated_at.desc(), AnalysisReport.id.asc())
    if project_id is not None:
        stmt = stmt.where(AnalysisReport.project_id == project_id)
    elif standalone_only:
        stmt = stmt.where(AnalysisReport.project_id.is_(None))

    rows = (await db.scalars(stmt)).all()
    caps_map = await evaluate_reports_capabilities_batch(ctx, db, rows)
    items: list[dto.ReportItem] = []
    for row in rows:
        caps = caps_map[row.id]
        if not caps.can_view:
            continue
        items.append(_to_report_item(row, caps=caps))

    return dto.ReportList(items=items, can_create=has_permission(ctx, ANALYSIS_CANVAS_MANAGE))


async def get_report(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    report_id: UUID,
) -> dto.ReportItem:
    """获取单份分析报告定义详情（非授权成员返回 404）。"""
    _require_report_employee(ctx)
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)
    require_permission(ctx, ANALYSIS_CANVAS_READ)

    row = await db.get(AnalysisReport, report_id)
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "分析报告不存在")
    caps = await evaluate_report_capabilities(ctx, db, row)
    if not caps.can_view:
        raise AppError(ErrorCode.NOT_FOUND, "分析报告不存在")
    return _to_report_item(row, caps=caps)


async def _collect_report_snapshot_protected_image_ids(db: AsyncSession, *, report_id: UUID) -> set[UUID]:
    """收集指定报告所有不可变历史快照仍在引用的受控图片文件编号，防止草稿修改时误释放历史快照图片。"""
    rows = (
        await db.scalars(
            sa.select(AnalysisReportSnapshot.frozen_blocks_json).where(AnalysisReportSnapshot.report_id == report_id)
        )
    ).all()
    protected: set[UUID] = set()
    for blocks_json in rows:
        if isinstance(blocks_json, list):
            protected.update(report_assets.extract_raw_blocks_image_ids(blocks_json))
    return protected


def _brand_style_from_evidence(evidence: Mapping[str, Any] | None) -> dto.ReportBrandStyle | None:
    if not isinstance(evidence, Mapping):
        return None
    raw = evidence.get("brand_style")
    if not isinstance(raw, Mapping) or not any(v is not None for v in raw.values()):
        return None
    try:
        return dto.ReportBrandStyle.model_validate(
            {
                "header_title": raw.get("header_title"),
                "header_subtitle": raw.get("header_subtitle"),
                "footer_text": raw.get("footer_text"),
                "accent_color": raw.get("accent_color") or "#1D4ED8",
                "header_bg_color": raw.get("header_bg_color") or "#F8FAFC",
                "theme_preset": raw.get("theme_preset") or "classic",
                "logo_file_id": raw.get("logo_file_id"),
            }
        )
    except Exception:
        return None


async def upload_report_image(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    request: Request,
    storage_root: Path,
    clock: UtcClock,
) -> dto.UploadedReportImageResponse:
    """上传分析报告受控图片（仅限 PNG/JPG/JPEG/WEBP/GIF，流式嗅探并扣减租户存储配额，暂存待绑定）。"""
    now = read_clock(clock)
    max_inline_bytes = files_service.get_upload_max_bytes(ctx.tenant_id, purpose="inline_image")
    try:
        form = await request.form(max_files=1, max_fields=4, max_part_size=max_inline_bytes)
    except Exception:
        raise AppError(ErrorCode.VALIDATION_FAILED, "图片上传表单格式无效或文件体积超过上限") from None

    upload = form.get("file")
    if upload is None or isinstance(upload, str):
        with contextlib.suppress(Exception):
            await form.close()
        raise AppError(ErrorCode.VALIDATION_FAILED, "请上传有效的图片文件（字段名 file）")

    final_path: Path | None = None
    try:
        guard = await enter_tenant_write_guard(
            ctx,
            platform,
            db,
            required_permission=ANALYSIS_CANVAS_MANAGE,
            clock=lambda: now,
        )
        fresh_ctx = guard.ctx
        owner_account_id, owner_employee_id = _require_report_employee(fresh_ctx)
        require_permission(fresh_ctx, ANALYSIS_CANVAS_READ)
        record, final_path = await files_service.stage_upload(
            db,
            platform,
            tenant_id=fresh_ctx.tenant_id,
            owner_account_id=owner_account_id,
            owner_employee_id=owner_employee_id,
            purpose="inline_image",
            filename=upload.filename or "",
            declared_content_type=upload.content_type,
            chunks=_iter_upload_chunks(upload),
            storage_root=storage_root,
            clock=lambda: now,
        )
        resp = dto.UploadedReportImageResponse(
            file_id=record.id,
            original_name=record.original_name,
            extension=record.extension,
            mime_type=record.mime_type,
            size_bytes=record.size_bytes,
        )
        await db.commit()
        await platform.rollback()
        return resp
    except BaseException:
        if db.in_transaction():
            await db.rollback()
        if platform.in_transaction():
            await platform.rollback()
        if final_path is not None:
            with contextlib.suppress(OSError):
                final_path.unlink()
        raise
    finally:
        with contextlib.suppress(Exception):
            await upload.close()
        with contextlib.suppress(Exception):
            await form.close()


async def download_staged_report_image(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    file_id: UUID,
    storage_root: Path,
    delivery_mode: FileDeliveryMode,
) -> Response:
    """预览本人上传的暂存分析报告图片（他人或非图片暂存文件一律返回 404）。"""
    account_id, employee_id = _require_report_employee(ctx)
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)
    require_permission(ctx, ANALYSIS_CANVAS_READ)

    sf = await files_service.get_stored_file_by_id(db, file_id)
    if (
        sf is None
        or sf.status != FileStatus.STAGED.value
        or sf.owner_account_id != account_id
        or sf.owner_employee_id != employee_id
        or sf.extension.lower() not in files_service.INLINE_IMAGE_EXTENSIONS
    ):
        raise AppError(ErrorCode.NOT_FOUND, "暂存报告图片不存在")
    resp = await files_service.deliver(
        sf,
        tenant_id=ctx.tenant_id,
        storage_root=storage_root,
        delivery_mode=delivery_mode,
    )
    resp.headers["Cache-Control"] = "private, no-store"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    return resp


async def download_report_image(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    report_id: UUID,
    file_id: UUID,
    publish_version: int | None,
    storage_root: Path,
    delivery_mode: FileDeliveryMode,
) -> Response:
    """鉴权读取分析报告或指定静态快照内的受控图片（强制核验报告/快照实时权限与图片归属，杜绝越权或 IDOR）。"""
    _require_report_employee(ctx)
    if publish_version is not None:
        fresh_ctx, snapshot = await _load_and_verify_snapshot_live_access(
            ctx,
            db,
            platform,
            report_id=report_id,
            publish_version=publish_version,
            require_export=False,
        )
        referenced_ids = set(report_assets.extract_raw_blocks_image_ids(snapshot.frozen_blocks_json or []))
        if file_id not in referenced_ids:
            raise AppError(ErrorCode.NOT_FOUND, "指定静态快照未引用该图片")
        target_ctx = fresh_ctx
    else:
        await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        target_ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)
        require_permission(target_ctx, ANALYSIS_CANVAS_READ)
        report = await db.get(AnalysisReport, report_id)
        if report is None:
            raise AppError(ErrorCode.NOT_FOUND, "分析报告不存在")
        caps = await evaluate_report_capabilities(target_ctx, db, report)
        if not caps.can_view:
            raise AppError(ErrorCode.NOT_FOUND, "分析报告不存在")
        referenced_ids = set(report_assets.extract_raw_blocks_image_ids(report.blocks_json or []))
        if file_id not in referenced_ids:
            raise AppError(ErrorCode.NOT_FOUND, "该分析报告未引用指定图片")

    sf = await files_service.get_stored_file_by_id(db, file_id)
    if (
        sf is None
        or sf.status != FileStatus.BOUND.value
        or sf.bound_object_type != report_assets.REPORT_IMAGE_OBJECT_TYPE
        or sf.bound_object_id != str(report_id)
        or sf.extension.lower() not in files_service.INLINE_IMAGE_EXTENSIONS
    ):
        raise AppError(ErrorCode.NOT_FOUND, "报告图片文件不存在或已失效")

    resp = await files_service.deliver(
        sf,
        tenant_id=target_ctx.tenant_id,
        storage_root=storage_root,
        delivery_mode=delivery_mode,
    )
    resp.headers["Cache-Control"] = "private, no-store"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    return resp


async def create_report(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    payload: dto.ReportCreate,
    clock: UtcClock,
    storage_root: Path | None = None,
) -> dto.ReportChange:
    """创建动态或静态分析报告，绑定受控图片、提取去重 canvas_ids 并写入审计。"""
    ctx = (
        await enter_tenant_write_guard(ctx, platform, db, required_permission=ANALYSIS_CANVAS_MANAGE, clock=clock)
    ).ctx
    account_id, employee_id = _require_report_employee(ctx)
    require_permission(ctx, ANALYSIS_CANVAS_READ)

    if payload.project_id is not None:
        proj = await evaluate_project_access(db, ctx=ctx, project_id=payload.project_id)
        if not proj.can_read:
            raise AppError(ErrorCode.NOT_FOUND, "分析项目不存在")
        if not proj.can_edit_assets:
            raise AppError(ErrorCode.PERMISSION_DENIED, "当前项目角色或归档状态不允许创建分析报告")

    await _validate_report_block_references(ctx, db, payload.blocks)

    now = read_clock(clock)
    clean_desc = payload.description.strip() if payload.description else None
    report_id = uuid4()
    row = AnalysisReport(
        id=report_id,
        project_id=payload.project_id,
        title=payload.title.strip(),
        description=clean_desc or None,
        mode=payload.mode.value,
        blocks_json=[block.model_dump(mode="json") for block in payload.blocks],
        canvas_ids=_extract_report_canvas_ids(payload.blocks),
        latest_published_version=0,
        version=1,
        owner_employee_id=employee_id,
        created_at=now,
        updated_at=now,
    )
    db.add(row)
    await db.flush()

    desired_images = report_assets.extract_blocks_image_ids(payload.blocks)
    if desired_images:
        if storage_root is None:
            raise RuntimeError("保存含图片的分析报告时必须提供 storage_root")
        await report_assets.sync_object_image_bindings(
            db,
            tenant_id=ctx.tenant_id,
            owner_account_id=account_id,
            object_type=report_assets.REPORT_IMAGE_OBJECT_TYPE,
            object_id=str(row.id),
            desired_file_ids=desired_images,
            protected_file_ids=set(),
            storage_root=storage_root,
            now=now,
        )

    await write_tenant_audit(
        db,
        action=TenantAuditAction.ANALYSIS_REPORT_WRITE,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=account_id,
        actor_employee_id=employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="analysis_report",
        target_id=row.id,
        detail={
            "report_id": str(row.id),
            "version": row.version,
            "mode": row.mode,
            "operation": "create",
            "title": row.title,
        },
    )
    await db.commit()
    return dto.ReportChange(id=row.id, version=row.version)


async def update_report(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    report_id: UUID,
    payload: dto.ReportUpdate,
    clock: UtcClock,
    storage_root: Path | None = None,
) -> dto.ReportChange:
    """更新分析报告定义（带乐观锁、项目归档保护、受控图片同步与历史快照留存保护；不影响已发布快照）。"""
    ctx = (
        await enter_tenant_write_guard(ctx, platform, db, required_permission=ANALYSIS_CANVAS_MANAGE, clock=clock)
    ).ctx
    account_id, employee_id = _require_report_employee(ctx)
    require_permission(ctx, ANALYSIS_CANVAS_READ)

    row = await db.get(AnalysisReport, report_id, with_for_update=True)
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "分析报告不存在")
    can_read, can_edit = await _evaluate_report_access(ctx, db, row)
    if not can_read:
        raise AppError(ErrorCode.NOT_FOUND, "分析报告不存在")
    if not can_edit:
        raise AppError(ErrorCode.PERMISSION_DENIED, "当前角色或项目归档状态不允许修改该分析报告")
    if row.version != payload.version:
        raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "分析报告已变更，请刷新后重试")

    now = read_clock(clock)
    if payload.blocks is not None:
        await _validate_report_block_references(ctx, db, payload.blocks)
        desired_images = report_assets.extract_blocks_image_ids(payload.blocks)
        old_images = report_assets.extract_raw_blocks_image_ids(row.blocks_json or [])
        if desired_images or old_images:
            if storage_root is None:
                raise RuntimeError("更新含图片的分析报告时必须提供 storage_root")
            protected_images = await _collect_report_snapshot_protected_image_ids(db, report_id=row.id)
            await report_assets.sync_object_image_bindings(
                db,
                tenant_id=ctx.tenant_id,
                owner_account_id=account_id,
                object_type=report_assets.REPORT_IMAGE_OBJECT_TYPE,
                object_id=str(row.id),
                desired_file_ids=desired_images,
                protected_file_ids=protected_images,
                storage_root=storage_root,
                now=now,
            )
        row.blocks_json = [block.model_dump(mode="json") for block in payload.blocks]
        row.canvas_ids = _extract_report_canvas_ids(payload.blocks)
    if payload.title is not None:
        row.title = payload.title.strip()
    if payload.description is not None:
        row.description = payload.description.strip() or None
    if payload.mode is not None:
        row.mode = payload.mode.value

    row.version += 1
    row.updated_at = now
    await db.flush()

    await write_tenant_audit(
        db,
        action=TenantAuditAction.ANALYSIS_REPORT_WRITE,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=account_id,
        actor_employee_id=employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="analysis_report",
        target_id=row.id,
        detail={
            "report_id": str(row.id),
            "version": row.version,
            "mode": row.mode,
            "operation": "update",
            "title": row.title,
        },
    )
    await db.commit()
    return dto.ReportChange(id=row.id, version=row.version)


async def delete_report(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    report_id: UUID,
    clock: UtcClock,
    version: int | None = None,
) -> dto.ReportDeleteResponse:
    """删除分析报告及其关联快照、内部分享与绑定受控图片（带权限与可选乐观锁核验并记录审计）。"""
    ctx = (
        await enter_tenant_write_guard(ctx, platform, db, required_permission=ANALYSIS_CANVAS_MANAGE, clock=clock)
    ).ctx
    account_id, employee_id = _require_report_employee(ctx)
    require_permission(ctx, ANALYSIS_CANVAS_READ)

    row = await db.get(AnalysisReport, report_id, with_for_update=True)
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "分析报告不存在")
    caps = await evaluate_report_capabilities(ctx, db, row)
    if not caps.can_view:
        raise AppError(ErrorCode.NOT_FOUND, "分析报告不存在")
    # BL-056：仅所有者或项目编辑者可删除报告；非所有者即便持全局管理码或获授内部分享 edit 亦不可删除原资产
    can_delete = caps.is_owner or (caps.via_project_role and caps.can_edit)
    if not can_delete:
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "当前角色或分享权限不允许删除该分析报告",
            detail={"reason": "report_delete_denied"},
        )
    if version is not None and row.version != version:
        raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "分析报告已变更，请刷新后重试")

    snap_title = row.title
    snap_version = row.version
    snap_mode = row.mode
    now = read_clock(clock)
    await delete_asset_shares(db, asset_type=AnalysisShareAssetType.REPORT, asset_id=row.id)
    await files_service.release_bound_files(
        db,
        tenant_id=ctx.tenant_id,
        object_type=report_assets.REPORT_IMAGE_OBJECT_TYPE,
        object_id=str(row.id),
        now=now,
    )
    await db.delete(row)
    await db.flush()

    await write_tenant_audit(
        db,
        action=TenantAuditAction.ANALYSIS_REPORT_WRITE,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=account_id,
        actor_employee_id=employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="analysis_report",
        target_id=report_id,
        detail={
            "report_id": str(report_id),
            "version": snap_version,
            "mode": snap_mode,
            "operation": "delete",
            "title": snap_title,
        },
    )
    await db.commit()
    return dto.ReportDeleteResponse(id=report_id)


async def append_finding_to_report(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    payload: dto.AppendFindingToReportRequest,
    clock: UtcClock,
) -> dto.AppendFindingToReportResponse:
    """将主动洞察或自主探索发现一键加入分析报告草稿（BL-009C）。

    安全不变量：
    1. 服务端权威核验来源任务（owner + canvas_id + base_canvas_version == canvas.version）与 findings_json，
       杜绝客户端伪造发现文案、分类或运行号；
    2. 严禁将基于未保存/未采纳工作副本节点或与正式画布子图不一致的发现直接写入报告（422 拦截，
       提示先应用工作副本并保存正式画布）；
    3. 严格执行 Q43 依据绑定要求，事实/统计发现及数值断言必须绑定已保存正式画布中的有效计算节点。
    """
    ctx = (
        await enter_tenant_write_guard(ctx, platform, db, required_permission=ANALYSIS_CANVAS_MANAGE, clock=clock)
    ).ctx
    account_id, employee_id = _require_report_employee(ctx)
    require_permission(ctx, ANALYSIS_CANVAS_READ)

    canvas = await db.get(AnalysisCanvas, payload.canvas_id)
    if canvas is None or not (await canvas_access(ctx, db, canvas)).can_view:
        raise AppError(ErrorCode.NOT_FOUND, "关联分析画布不存在或无权访问")

    formal_plan = stored_plan(canvas)
    if await authorized_dependencies(ctx, db, formal_plan.dataset_ids, project_id=canvas.project_id) is None:
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "画布依赖的来源数据集权限已变更或撤销，无法将发现加入分析报告",
            detail={"reason": "finding_source_dependency_revoked"},
        )

    source_task = await db.get(AnalysisAutonomousTask, payload.source_task_id)
    if source_task is None or source_task.owner_employee_id != employee_id or source_task.canvas_id != canvas.id:
        raise AppError(
            ErrorCode.NOT_FOUND,
            "来源探索或主动洞察任务不存在或无权引用",
            detail={"reason": "finding_source_task_not_found"},
        )
    if int(source_task.base_canvas_version) != int(canvas.version):
        raise AppError(
            ErrorCode.OBJECT_VERSION_CONFLICT,
            "正式画布版本在发现生成后已变更，原发现依据已过期，请重新运行探索或洞察后再加入报告",
            detail={
                "reason": "finding_canvas_version_stale",
                "task_base_version": int(source_task.base_canvas_version),
                "current_canvas_version": int(canvas.version),
            },
        )

    raw_findings = source_task.findings_json or []
    if payload.finding_index >= len(raw_findings):
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "来源任务中不存在指定序号的发现条目",
            detail={"reason": "finding_index_out_of_range", "finding_index": payload.finding_index},
        )
    finding = p3a.AutonomousFindingItem.model_validate(raw_findings[payload.finding_index])
    if finding.category == "limitation":
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "局限性提示条目不支持直接作为 AI 结论块加入分析报告",
            detail={"reason": "finding_limitation_not_reportable"},
        )

    working_plan = Plan.model_validate(source_task.working_plan_json)
    bound_canvas_id: UUID | None = None
    bound_node_id: str | None = None
    bound_port = finding.evidence_port or "output"
    if finding.evidence_node_id is not None:
        formal_node = next((node for node in formal_plan.nodes if node.id == finding.evidence_node_id), None)
        if formal_node is None:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "该发现基于尚未保存至正式画布的工作副本节点，请先将工作副本应用到草稿并保存正式画布后再加入分析报告",
                detail={
                    "reason": "finding_working_copy_not_saved",
                    "canvas_id": str(canvas.id),
                    "node_id": finding.evidence_node_id,
                },
            )
        if finding.evidence_port is None and formal_node.info.outputs:
            bound_port = formal_node.info.outputs[0].name
        if bound_port not in {p.name for p in formal_node.info.outputs}:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "发现关联的证据节点输出端口在当前正式画布中不存在",
                detail={
                    "reason": "finding_evidence_port_invalid",
                    "canvas_id": str(canvas.id),
                    "node_id": finding.evidence_node_id,
                    "port": bound_port,
                },
            )
        working_node = next((node for node in working_plan.nodes if node.id == finding.evidence_node_id), None)
        if working_node is None:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "来源任务工作副本中缺少对应证据节点，无法核验证据一致性",
                detail={"reason": "finding_working_node_missing", "node_id": finding.evidence_node_id},
            )
        formal_sub, _ = export_service._extract_target_subplan(formal_plan, finding.evidence_node_id)
        working_sub, _ = export_service._extract_target_subplan(working_plan, finding.evidence_node_id)

        def _canonical_subplan_sig(sub: Plan) -> str:
            canonical = {
                "schema_version": sub.schema_version,
                "nodes": [
                    {
                        "id": node.id,
                        "type": node.type,
                        "config_version": node.config_version,
                        "config": node.config.model_dump(mode="json"),
                    }
                    for node in sorted(sub.nodes, key=lambda item: item.id)
                ],
                "edges": sorted(
                    (edge.source, edge.source_port, edge.target, edge.target_port, edge.ordinal) for edge in sub.edges
                ),
            }
            return digest(json.dumps(canonical, sort_keys=True, ensure_ascii=False, separators=(",", ":")))

        if _canonical_subplan_sig(formal_sub) != _canonical_subplan_sig(working_sub):
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "工作副本中该证据节点及其上游配置与正式画布不一致，请先保存正式画布后再加入分析报告",
                detail={"reason": "finding_working_copy_diverged", "node_id": finding.evidence_node_id},
            )
        if finding.calculation_evidence is not None and (
            finding.calculation_evidence.node_id != finding.evidence_node_id
            or (finding.evidence_run_id is not None and finding.calculation_evidence.run_id != finding.evidence_run_id)
        ):
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "发现携带的计算证据索引与绑定节点或运行号不一致，已拒绝写入报告",
                detail={"reason": "finding_calculation_evidence_mismatch"},
            )
        bound_canvas_id = canvas.id
        bound_node_id = finding.evidence_node_id

    note_parts: list[str] = [f"来源任务：{source_task.id}（发现 #{payload.finding_index + 1}）"]
    if finding.evidence_run_id is not None:
        note_parts.append(f"运行号：{finding.evidence_run_id}")
    if finding.scope_summary:
        note_parts.append(f"口径与范围：{finding.scope_summary}")
    evidence_note = " ｜ ".join(note_parts)[:500]

    new_block = dto.ReportBlock(
        block_id=f"finding_{uuid4().hex[:10]}",
        block_type="ai_conclusion",
        title=finding.title[:120],
        content=finding.detail[:2000],
        canvas_id=bound_canvas_id,
        node_id=bound_node_id,
        port=bound_port,
        conclusion_category=finding.category,
        evidence_note=evidence_note,
    )
    if dto.ai_conclusion_requires_binding(new_block) and new_block.canvas_id is None:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "事实、统计发现或含数值断言的主动洞察必须绑定已保存画布中的有效证据节点后方可加入分析报告（遵循 Q43）",
            detail={"reason": "ai_conclusion_missing_evidence_binding"},
        )

    now = read_clock(clock)
    if payload.target_report_id is not None:
        report = await db.get(AnalysisReport, payload.target_report_id, with_for_update=True)
        if report is None:
            raise AppError(ErrorCode.NOT_FOUND, "目标分析报告不存在")
        can_read, can_edit = await _evaluate_report_access(ctx, db, report)
        if not can_read:
            raise AppError(ErrorCode.NOT_FOUND, "目标分析报告不存在")
        if not can_edit:
            raise AppError(ErrorCode.PERMISSION_DENIED, "当前角色或项目归档状态不允许修改目标分析报告")
        if payload.expected_version is not None and report.version != payload.expected_version:
            raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "目标分析报告已变更，请刷新后重试")

        existing_blocks = [dto.ReportBlock.model_validate(item) for item in (report.blocks_json or [])]
        if len(existing_blocks) >= 100:
            raise AppError(ErrorCode.VALIDATION_FAILED, "目标分析报告内容块数量已达上限（100 块）")
        next_blocks = [*existing_blocks, new_block]
        report.blocks_json = [blk.model_dump(mode="json") for blk in next_blocks]
        report.canvas_ids = _extract_report_canvas_ids(next_blocks)
        report.version += 1
        report.updated_at = now
        await db.flush()

        await write_tenant_audit(
            db,
            action=TenantAuditAction.ANALYSIS_REPORT_WRITE,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=account_id,
            actor_employee_id=employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="analysis_report",
            target_id=report.id,
            detail={
                "report_id": str(report.id),
                "version": report.version,
                "mode": report.mode,
                "operation": "append_finding",
                "title": report.title,
            },
        )
        await db.commit()
        return dto.AppendFindingToReportResponse(
            report_id=report.id,
            report_title=report.title,
            report_version=report.version,
            block_id=new_block.block_id,
            created_new=False,
        )

    if canvas.project_id is not None:
        proj = await evaluate_project_access(db, ctx=ctx, project_id=canvas.project_id)
        if not proj.can_read or not proj.can_edit_assets:
            raise AppError(ErrorCode.PERMISSION_DENIED, "当前项目角色或归档状态不允许新建分析报告草稿")

    report_title = (payload.new_report_title or f"{canvas.name} · 洞察摘录报告")[:120]
    row = AnalysisReport(
        id=uuid4(),
        project_id=canvas.project_id,
        title=report_title,
        description=f"基于画布「{canvas.name}」主动洞察发现生成的分析报告草稿"[:255],
        mode=AnalysisReportMode.DYNAMIC.value,
        blocks_json=[new_block.model_dump(mode="json")],
        canvas_ids=_extract_report_canvas_ids([new_block]),
        latest_published_version=0,
        version=1,
        owner_employee_id=employee_id,
        created_at=now,
        updated_at=now,
    )
    db.add(row)
    await db.flush()

    await write_tenant_audit(
        db,
        action=TenantAuditAction.ANALYSIS_REPORT_WRITE,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=account_id,
        actor_employee_id=employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="analysis_report",
        target_id=row.id,
        detail={
            "report_id": str(row.id),
            "version": row.version,
            "mode": row.mode,
            "operation": "create_from_finding",
            "title": row.title,
        },
    )
    await db.commit()
    return dto.AppendFindingToReportResponse(
        report_id=row.id,
        report_title=row.title,
        report_version=row.version,
        block_id=new_block.block_id,
        created_new=True,
    )


@dataclass(frozen=True, slots=True)
class _PreparedReportBlockTask:
    """只读快照预检后物化到内存的单个报告块执行任务（脱离数据库会话状态）。"""

    block: dto.ReportBlock
    canvas_id: UUID
    canvas_name: str
    canvas_version: int
    canvas_project_id: UUID | None
    canvas_is_recipe: bool
    sub_plan: Plan
    plan_sha256: str
    order_sensitive: bool
    parameters_declared: list[Parameter]
    parameter_values: dict[str, Scalar]
    policy_overrides: dict[UUID, EffectiveDatasetAccess]
    source_versions: list[dict[str, Any]]
    evaluated_sources: list[scope_verify.EvaluatedSource]
    extra_ops_by_source: dict[UUID, tuple[str, ...]]
    org_match_scope: dict[str, Any]


async def render_dynamic_report(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    report_id: UUID,
    parameter_values: Mapping[str, Scalar] | None,
    box: SecretBox,
    settings: Settings,
    clock: UtcClock,
) -> dto.DynamicReportRenderResponse:
    """动态报告实时渲染：逐块按查看者实时权限执行画布节点，返回最新数值与来源版本，无权块静默返回 denied。"""
    _require_report_employee(ctx)
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)
    require_permission(ctx, ANALYSIS_CANVAS_READ)

    report = await db.get(AnalysisReport, report_id)
    if report is None:
        raise AppError(ErrorCode.NOT_FOUND, "分析报告不存在")
    caps = await evaluate_report_capabilities(ctx, db, report)
    if not caps.can_view:
        raise AppError(ErrorCode.NOT_FOUND, "分析报告不存在")
    if not caps.can_run:
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "当前分享权限未开放动态渲染运行该分析报告",
            detail={"reason": "report_run_denied"},
        )

    report_id_val = report.id
    report_version_val = report.version
    report_title = report.title
    report_mode = AnalysisReportMode(report.mode)
    blocks = [dto.ReportBlock.model_validate(item) for item in (report.blocks_json or [])]
    rendered_at = read_clock(clock)
    runtime_params = dict(parameter_values or {})
    if runtime_params and not caps.can_interact:
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "当前分享权限未开放分析报告交互参数调整",
            detail={"reason": "report_interact_denied"},
        )
    can_execute_any = has_permission(ctx, ANALYSIS_CANVAS_EXECUTE) and has_permission(ctx, ANALYSIS_DATASET_READ)

    effective_brand_style = await report_assets.load_effective_brand_style(db)
    immediate_blocks: dict[str, dto.RenderedReportBlock] = {}
    prepared_tasks: dict[str, _PreparedReportBlockTask] = {}
    canvas_params_by_id: dict[UUID, tuple[str, list[Parameter]]] = {}

    # 1. 只读快照预检每个数据块权限与依赖来源元数据
    for block in blocks:
        if block.block_type == "text":
            immediate_blocks[block.block_id] = dto.RenderedReportBlock(
                block_id=block.block_id,
                block_type=block.block_type,
                title=block.title,
                status="ok",
                content=block.content,
                conclusion_category=block.conclusion_category,
                evidence_note=block.evidence_note,
            )
            continue
        if block.block_type == "image":
            immediate_blocks[block.block_id] = dto.RenderedReportBlock(
                block_id=block.block_id,
                block_type=block.block_type,
                title=block.title,
                status="ok",
                image_file_id=block.image_file_id,
                image_alt=block.image_alt,
                image_caption=block.image_caption,
                evidence_note=block.evidence_note,
            )
            continue
        if block.block_type == "ai_conclusion" and block.canvas_id is None:
            immediate_blocks[block.block_id] = _render_unbound_ai_conclusion_block(block)
            continue

        if not can_execute_any or block.canvas_id is None or block.node_id is None:
            immediate_blocks[block.block_id] = _denied_block(block)
            continue

        canvas = await db.get(AnalysisCanvas, block.canvas_id)
        if canvas is None:
            immediate_blocks[block.block_id] = _denied_block(block)
            continue
        c_access = await canvas_access(ctx, db, canvas)
        if not c_access.can_run:
            immediate_blocks[block.block_id] = _denied_block(block)
            continue

        if canvas.project_id is not None and not c_access.via_internal_share:
            proj = await evaluate_project_access(db, ctx=ctx, project_id=canvas.project_id)
            if not proj.can_read or not proj.can_run:
                immediate_blocks[block.block_id] = _denied_block(block)
                continue

        try:
            plan = stored_plan(canvas)
            sub_plan, graph = export_service._extract_target_subplan(plan, block.node_id)
            target_node = next((n for n in graph.order if n.id == block.node_id), None)
            if target_node is None or block.port not in {p.name for p in target_node.info.outputs}:
                immediate_blocks[block.block_id] = _error_block(block)
                continue
            export_service._check_python_confirmed(canvas, sub_plan)
        except AppError as exc:
            immediate_blocks[block.block_id] = (
                _denied_block(block) if exc.code is ErrorCode.PERMISSION_DENIED else _error_block(block)
            )
            continue

        if any(isinstance(node, ExcelNode) for node in graph.order):
            immediate_blocks[block.block_id] = _denied_block(block)
            continue

        dep_ids = sorted({node.config.dataset_id for node in graph.order if isinstance(node, DatasetNode)})
        extra_ops_by_source = export_service._required_extra_operations_by_source(graph)
        evaluated_sources: list[scope_verify.EvaluatedSource] = []
        policy_overrides: dict[UUID, EffectiveDatasetAccess] = {}
        source_versions: list[dict[str, Any]] = []
        denied_any = False

        for ds_id in dep_ids:
            ds = await db.get(AnalysisDataset, ds_id)
            if ds is None:
                denied_any = True
                break
            evaluated, _reason = await scope_verify.evaluate_source_for_export(
                ctx,
                db,
                ds,
                project_id=canvas.project_id,
                require_export_operation=False,
            )
            if evaluated is None:
                denied_any = True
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
                denied_any = True
                break
            evaluated_sources.append(evaluated)
            policy_overrides[ds_id] = evaluated.policy_access
            source_versions.append(
                {
                    "dataset_id": str(evaluated.dataset_id),
                    "name": evaluated.dataset_name,
                    "kind": evaluated.definition.kind,
                    "version": evaluated.dataset_version,
                    "input_version": evaluated.definition.file.input_version if evaluated.definition.file else None,
                }
            )

        if denied_any:
            immediate_blocks[block.block_id] = _denied_block(block)
            continue

        parameters_declared = [Parameter.model_validate(p) for p in (canvas.parameters or [])]
        canvas_params_by_id[canvas.id] = (canvas.name, parameters_declared)
        merged_params = _select_block_parameters(sub_plan, parameters_declared, block.parameters, runtime_params)
        prepared_tasks[block.block_id] = _PreparedReportBlockTask(
            block=block,
            canvas_id=canvas.id,
            canvas_name=canvas.name,
            canvas_version=canvas.version,
            canvas_project_id=canvas.project_id,
            canvas_is_recipe=canvas.is_recipe,
            sub_plan=sub_plan,
            plan_sha256=digest(sub_plan.model_dump_json()),
            order_sensitive=isinstance(target_node, SortNode),
            parameters_declared=parameters_declared,
            parameter_values=merged_params,
            policy_overrides=policy_overrides,
            source_versions=source_versions,
            evaluated_sources=evaluated_sources,
            extra_ops_by_source=extra_ops_by_source,
            org_match_scope={},
        )

    param_conflicts = _detect_parameter_kind_conflicts(canvas_params_by_id)
    _assert_no_conflicting_runtime_parameters(runtime_values=runtime_params, conflicts=param_conflicts)
    for task in prepared_tasks.values():
        _validate_block_parameter_types(
            task.parameters_declared,
            task.parameter_values,
            canvas_name=task.canvas_name,
            block_id=task.block.block_id,
        )

    # 2. 逐块执行实时计算
    executed_blocks: dict[str, dto.RenderedReportBlock] = {}
    for block_id, task in prepared_tasks.items():
        block = task.block
        assert block.node_id is not None
        block_run_id = uuid4()
        try:
            target_state, visible_frame = await export_service._execute_target_node_full(
                ctx,
                db,
                platform,
                plan=task.sub_plan,
                parameters=task.parameters_declared,
                parameter_values=task.parameter_values,
                node_id=block.node_id,
                port=block.port,
                run_id=block_run_id,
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
            executed_blocks[block_id] = (
                _denied_block(block) if exc.code is ErrorCode.PERMISSION_DENIED else _error_block(block)
            )
            continue

        executed_blocks[block_id] = _build_executed_report_block(
            block=block,
            task=task,
            run_id=block_run_id,
            target_state=target_state,
            visible_frame=visible_frame,
        )

    if db.in_transaction():
        await db.rollback()

    ordered_blocks = [
        immediate_blocks[b.block_id] if b.block_id in immediate_blocks else executed_blocks[b.block_id] for b in blocks
    ]
    return dto.DynamicReportRenderResponse(
        report_id=report_id_val,
        report_version=report_version_val,
        title=report_title,
        mode=report_mode,
        rendered_at=rendered_at,
        brand_style=effective_brand_style,
        blocks=ordered_blocks,
    )


async def _collect_business_rule_versions(
    db: AsyncSession,
    *,
    canvas_versions_map: Mapping[UUID, int],
    plans: list[Plan],
) -> dict[str, Any]:
    """收集关联画布历史版本及节点（含子流程步骤）引用的全部业务标准化规则集版本快照（用于冻结复核依据）。"""
    canvas_rule_versions: dict[str, dict[str, list[int]]] = {}
    referenced_versions: dict[UUID, set[int]] = {}
    unlocked_rule_ids: set[UUID] = set()

    if canvas_versions_map:
        for cid, cver in canvas_versions_map.items():
            cv_row = await db.scalar(
                sa.select(AnalysisCanvasVersion).where(
                    AnalysisCanvasVersion.canvas_id == cid,
                    AnalysisCanvasVersion.version == cver,
                )
            )
            if cv_row is not None and cv_row.rule_versions:
                parsed = parse_rule_versions_map(cv_row.rule_versions, field_name="canvas_version.rule_versions")
                if parsed:
                    canvas_rule_versions[str(cid)] = parsed
                    for raw_rs_id, ver_list in parsed.items():
                        referenced_versions.setdefault(UUID(raw_rs_id), set()).update(ver_list)

    # 递归提取所有运行计划（含子流程嵌套步骤）中的 standardize 规则版本引用
    for plan in plans:
        extracted = extract_rule_versions_from_definition(plan.model_dump(mode="json"))
        for raw_rs_id, ver_list in extracted.items():
            try:
                rs_uuid = UUID(raw_rs_id)
            except ValueError:
                continue
            referenced_versions.setdefault(rs_uuid, set()).update(ver_list)
        for node in plan.nodes:
            cfg = node.model_dump(mode="json").get("config")
            if isinstance(cfg, Mapping) and cfg.get("rule_set_id") and cfg.get("rule_version") is None:
                try:
                    unlocked_rule_ids.add(UUID(str(cfg["rule_set_id"])))
                except ValueError:
                    continue

    all_rule_ids = sorted(set(referenced_versions) | unlocked_rule_ids, key=str)
    business_rule_sets: dict[str, dict[str, Any]] = {}
    for rs_id in all_rule_ids:
        rs = await db.get(AnalysisRuleSet, rs_id)
        if rs is None:
            continue
        pinned_vers = sorted(referenced_versions.get(rs_id, ()))
        if not pinned_vers:
            pinned_vers = [rs.latest_version]
        rv_rows = (
            await db.scalars(
                sa.select(AnalysisRuleVersion).where(
                    AnalysisRuleVersion.rule_set_id == rs.id,
                    AnalysisRuleVersion.version_no.in_(pinned_vers),
                )
            )
        ).all()
        sha_by_ver = {int(row.version_no): row.rules_sha256 for row in rv_rows}
        primary_ver = pinned_vers[-1]
        business_rule_sets[str(rs.id)] = {
            "rule_set_id": str(rs.id),
            "name": rs.name,
            "rule_kind": rs.rule_kind,
            "version_no": primary_ver,
            "versions": pinned_vers,
            "rules_sha256": sha_by_ver.get(primary_ver),
            "version_hashes": {str(v): sha_by_ver.get(v) for v in pinned_vers},
        }

    return {
        "canvas_rule_versions": canvas_rule_versions,
        "business_rule_sets": business_rule_sets,
    }


def _compute_snapshot_sha256(
    *,
    report_id: UUID,
    publish_version: int,
    title: str,
    publish_note: str | None,
    frozen_blocks_json: list[dict[str, Any]],
    evidence_json: dict[str, Any],
) -> str:
    payload = {
        "schema_version": 1,
        "report_id": str(report_id),
        "publish_version": publish_version,
        "title": title,
        "publish_note": publish_note,
        "frozen_blocks": frozen_blocks_json,
        "evidence": evidence_json,
    }
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False).encode(
        "utf-8"
    )
    return hashlib.sha256(encoded).hexdigest()


async def publish_static_report(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    report_id: UUID,
    payload: dto.ReportPublishRequest,
    box: SecretBox,
    settings: Settings,
    clock: UtcClock,
) -> dto.ReportSnapshotDetail:
    """发布不可变静态报告快照：禁临时 Excel 与未保护涉人明细，按 run ∩ export + code/combine 实时计算并冻结证据。"""
    actor_account_id, actor_employee_id = _require_report_employee(ctx)
    require_permission(ctx, ANALYSIS_CANVAS_READ)
    require_permission(ctx, ANALYSIS_CANVAS_EXECUTE)
    require_permission(ctx, ANALYSIS_CANVAS_MANAGE)

    # 1. 一致性只读快照：核验报告编辑权、乐观锁、项目未归档、临时 Excel 红线与全部来源 run ∩ export + code/combine 权限
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)
    require_permission(ctx, ANALYSIS_CANVAS_READ)
    require_permission(ctx, ANALYSIS_CANVAS_EXECUTE)
    require_permission(ctx, ANALYSIS_CANVAS_MANAGE)
    await _verify_employee_account_binding(db, account_id=actor_account_id, employee_id=actor_employee_id)

    report = await db.get(AnalysisReport, report_id)
    if report is None:
        raise AppError(ErrorCode.NOT_FOUND, "分析报告不存在")
    rep_caps = await evaluate_report_capabilities(ctx, db, report)
    if not rep_caps.can_view:
        raise AppError(ErrorCode.NOT_FOUND, "分析报告不存在")
    if not rep_caps.can_edit or not rep_caps.can_run or not rep_caps.can_export:
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "当前角色、分享权限或项目归档状态不允许运行并封版发布该分析报告",
            detail={"reason": "report_publish_denied"},
        )
    if report.version != payload.version:
        raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "分析报告已变更，请刷新后重试")

    report_id_val = report.id
    report_project_id = report.project_id
    report_title = report.title
    report_version_val = report.version
    blocks = [dto.ReportBlock.model_validate(item) for item in (report.blocks_json or [])]

    prepared_tasks: dict[str, _PreparedReportBlockTask] = {}
    canvas_params_by_id: dict[UUID, tuple[str, list[Parameter]]] = {}
    canvas_meta: dict[str, dict[str, Any]] = {}
    canvas_versions_map: dict[UUID, int] = {}
    all_sub_plans: list[Plan] = []
    source_evidence_entries: list[dict[str, Any]] = []
    seen_source_keys: set[tuple[UUID, UUID]] = set()
    baseline_sources_by_key: dict[
        tuple[UUID, UUID], tuple[UUID | None, scope_verify.EvaluatedSource, tuple[str, ...]]
    ] = {}
    org_match_scopes: list[dict[str, Any]] = []
    publish_brand_style = await report_assets.load_effective_brand_style(db)
    publish_image_ids = report_assets.extract_blocks_image_ids(blocks)
    frozen_images_evidence: list[dict[str, Any]] = []
    if publish_image_ids:
        sf_map = await files_service.get_stored_files_by_ids(db, publish_image_ids)
        for img_id in publish_image_ids:
            sf = sf_map.get(img_id)
            if (
                sf is None
                or sf.status != FileStatus.BOUND.value
                or sf.bound_object_type != report_assets.REPORT_IMAGE_OBJECT_TYPE
                or sf.bound_object_id != str(report_id_val)
                or sf.extension.lower() not in files_service.INLINE_IMAGE_EXTENSIONS
            ):
                raise AppError(
                    ErrorCode.VALIDATION_FAILED,
                    "分析报告引用的受控图片不存在或绑定状态异常，禁止发布静态快照",
                    detail={"file_id": str(img_id), "reason": "report_image_unavailable"},
                )
            await files_service.verify_and_resolve_bound_file_path(
                db,
                tenant_id=ctx.tenant_id,
                file_id=sf.id,
                object_type=report_assets.REPORT_IMAGE_OBJECT_TYPE,
                object_id=str(report_id_val),
                storage_root=settings.file_storage_root,
            )
            frozen_images_evidence.append(
                {
                    "file_id": str(sf.id),
                    "original_name": sf.original_name,
                    "mime_type": sf.mime_type,
                    "size_bytes": int(sf.size_bytes),
                    "sha256": sf.sha256,
                    "retention_policy": "bound_until_report_delete",
                }
            )
    brand_style_evidence: dict[str, Any] | None = None
    if publish_brand_style is not None:
        brand_style_evidence = publish_brand_style.model_dump(mode="json")
        if publish_brand_style.logo_file_id is not None:
            logo_sf = await files_service.get_stored_file_by_id(db, publish_brand_style.logo_file_id)
            if (
                logo_sf is None
                or logo_sf.status != FileStatus.BOUND.value
                or logo_sf.bound_object_type != report_assets.REPORT_BRAND_OBJECT_TYPE
                or logo_sf.bound_object_id != report_assets.REPORT_BRAND_OBJECT_ID
            ):
                brand_style_evidence["logo_file_id"] = None
            else:
                await files_service.verify_and_resolve_bound_file_path(
                    db,
                    tenant_id=ctx.tenant_id,
                    file_id=logo_sf.id,
                    object_type=report_assets.REPORT_BRAND_OBJECT_TYPE,
                    object_id=report_assets.REPORT_BRAND_OBJECT_ID,
                    storage_root=settings.file_storage_root,
                )
                brand_style_evidence["logo_sha256"] = logo_sf.sha256
                brand_style_evidence["logo_mime_type"] = logo_sf.mime_type

    for block in blocks:
        if block.block_type in {"text", "image"}:
            continue
        if block.block_type == "ai_conclusion" and block.canvas_id is None:
            if dto.ai_conclusion_requires_binding(block):
                raise AppError(
                    ErrorCode.VALIDATION_FAILED,
                    "事实/统计发现类、未分类或标题/正文含数值断言的 AI 结论块必须绑定有效画布与节点运行依据，"
                    "禁止封版发布；纯文字评注请改用文本块",
                    detail={"block_id": block.block_id, "reason": "ai_conclusion_missing_evidence_binding"},
                )
            continue
        if block.canvas_id is None or block.node_id is None:
            raise AppError(ErrorCode.VALIDATION_FAILED, "数据报告块缺少关联画布或目标节点")

        canvas = await db.get(AnalysisCanvas, block.canvas_id)
        c_access = await canvas_access(ctx, db, canvas) if canvas is not None else None
        if canvas is None or c_access is None or not c_access.can_run or not c_access.can_export:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "报告引用了不存在或无权运行/导出的画布，无法发布静态快照",
                detail={"block_id": block.block_id, "canvas_id": str(block.canvas_id)},
            )
        if canvas.project_id is not None and not c_access.via_internal_share:
            proj = await evaluate_project_access(db, ctx=ctx, project_id=canvas.project_id)
            if not proj.can_read or not proj.can_run:
                raise AppError(
                    ErrorCode.PERMISSION_DENIED,
                    "当前项目角色无权执行报告引用的画布，无法发布静态快照",
                    detail={"block_id": block.block_id, "canvas_id": str(canvas.id)},
                )

        plan = stored_plan(canvas)
        sub_plan, graph = export_service._extract_target_subplan(plan, block.node_id)
        export_service._check_python_confirmed(canvas, sub_plan)
        target_node = next((n for n in graph.order if n.id == block.node_id), None)
        if target_node is None or block.port not in {p.name for p in target_node.info.outputs}:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "报告块引用的节点或输出端口无效",
                detail={"block_id": block.block_id, "node_id": block.node_id, "port": block.port},
            )

        # Phase 2 必检红线：严禁含未持久化零落盘临时 ExcelNode 的画布发布为静态报告
        if any(isinstance(node, ExcelNode) for node in graph.order):
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "报告引用的画布包含未持久化临时表格，禁止发布为静态报告，请先显式保存为持久文件数据集",
                detail={
                    "reason": "temp_excel_not_publishable",
                    "block_id": block.block_id,
                    "canvas_id": str(canvas.id),
                },
            )

        dep_ids = sorted({node.config.dataset_id for node in graph.order if isinstance(node, DatasetNode)})
        extra_ops_by_source = export_service._required_extra_operations_by_source(graph)
        evaluated_sources: list[scope_verify.EvaluatedSource] = []
        policy_overrides: dict[UUID, EffectiveDatasetAccess] = {}
        block_source_versions: list[dict[str, Any]] = []

        for ds_id in dep_ids:
            ds = await db.get(AnalysisDataset, ds_id)
            if ds is None:
                raise AppError(ErrorCode.PERMISSION_DENIED, "画布依赖的数据集不存在或不可用，无法发布静态快照")
            evaluated, denied_reason = await scope_verify.evaluate_source_for_export(
                ctx,
                db,
                ds,
                project_id=canvas.project_id,
                require_export_operation=True,
            )
            if evaluated is None:
                raise AppError(
                    ErrorCode.PERMISSION_DENIED,
                    "缺少依赖来源数据集的导出权限，无法发布静态报告快照",
                    detail={"dataset_id": str(ds_id), "reason": denied_reason or "export_denied"},
                )
            extra_ops = extra_ops_by_source.get(ds_id, ())
            op_ok, op_reason = await scope_verify.verify_extra_operations_cover_scope(
                ctx,
                db,
                ds,
                definition=evaluated.definition,
                project_id=canvas.project_id,
                extra_operations=extra_ops,
                baseline_scope_detail=evaluated.row_scope_detail,
                uses_legacy_object_grants=evaluated.policy_access.uses_legacy_object_grants,
            )
            if not op_ok:
                raise AppError(
                    ErrorCode.PERMISSION_DENIED,
                    "依赖来源数据集缺少目标子图所需的组合或代码授权，无法发布静态报告快照",
                    detail={"dataset_id": str(ds_id), "reason": op_reason or "operation_denied"},
                )

            evaluated_sources.append(evaluated)
            policy_overrides[ds_id] = evaluated.policy_access
            input_ver = (
                evaluated.definition.file.input_version
                if evaluated.definition.file
                else (evaluated.definition.derived.snapshot_version if evaluated.definition.derived else None)
            )
            block_source_versions.append(
                {
                    "dataset_id": str(evaluated.dataset_id),
                    "name": evaluated.dataset_name,
                    "kind": evaluated.definition.kind,
                    "version": evaluated.dataset_version,
                    "input_version": input_ver,
                }
            )

            source_key = (canvas.id, ds_id)
            req_ops = sorted({"run", "export", *extra_ops})
            if source_key not in seen_source_keys:
                seen_source_keys.add(source_key)
                baseline_sources_by_key[source_key] = (canvas.project_id, evaluated, extra_ops)
                source_evidence_entries.append(
                    {
                        "canvas_id": str(canvas.id),
                        "canvas_version": canvas.version,
                        "canvas_project_id": str(canvas.project_id) if canvas.project_id else None,
                        "dataset_id": str(evaluated.dataset_id),
                        "dataset_name": evaluated.dataset_name,
                        "kind": evaluated.definition.kind,
                        "dataset_version": evaluated.dataset_version,
                        "input_version": input_ver,
                        "active_batch_sha256s": list(evaluated.active_batch_sha256s),
                        "declared_columns": sorted(all_columns_for_definition(evaluated.definition)),
                        "row_scope_mode": evaluated.policy_access.row_scope_mode.value,
                        "row_scope_signature": evaluated.row_scope_signature,
                        "row_scope_detail": evaluated.row_scope_detail,
                        "required_operations": req_ops,
                        "field_levels": {col: lvl.value for col, lvl in evaluated.field_levels.items()},
                    }
                )
            else:
                # 同一 (canvas_id, dataset_id) 被多个不同节点块引用时，合并更严格的额外操作集合
                prev_proj, prev_eval, prev_ops = baseline_sources_by_key[source_key]
                merged_extra = tuple(sorted(set(prev_ops) | set(extra_ops)))
                baseline_sources_by_key[source_key] = (prev_proj, prev_eval, merged_extra)
                for entry in source_evidence_entries:
                    if entry["canvas_id"] == str(canvas.id) and entry["dataset_id"] == str(ds_id):
                        entry["required_operations"] = sorted(set(entry["required_operations"]) | set(req_ops))
                        break

        org_scope = await capture_org_match_scope(
            ctx,
            db,
            graph,
            execution_permissions=(ANALYSIS_CANVAS_READ, ANALYSIS_CANVAS_EXECUTE),
        )
        if org_scope.get("has_org_match"):
            org_match_scopes.append({"block_id": block.block_id, "canvas_id": str(canvas.id), **org_scope})

        full_plan_sha = digest(plan.model_dump_json())
        sub_plan_sha = digest(sub_plan.model_dump_json())
        canvas_versions_map[canvas.id] = canvas.version
        canvas_meta[str(canvas.id)] = {
            "canvas_id": str(canvas.id),
            "name": canvas.name,
            "version": canvas.version,
            "project_id": str(canvas.project_id) if canvas.project_id else None,
            "is_recipe": canvas.is_recipe,
            "plan_sha256": full_plan_sha,
        }
        all_sub_plans.append(sub_plan)

        parameters_declared = [Parameter.model_validate(p) for p in (canvas.parameters or [])]
        canvas_params_by_id[canvas.id] = (canvas.name, parameters_declared)
        merged_params = _select_block_parameters(
            sub_plan, parameters_declared, block.parameters, payload.parameter_values
        )
        prepared_tasks[block.block_id] = _PreparedReportBlockTask(
            block=block,
            canvas_id=canvas.id,
            canvas_name=canvas.name,
            canvas_version=canvas.version,
            canvas_project_id=canvas.project_id,
            canvas_is_recipe=canvas.is_recipe,
            sub_plan=sub_plan,
            plan_sha256=sub_plan_sha,
            order_sensitive=isinstance(target_node, SortNode),
            parameters_declared=parameters_declared,
            parameter_values=merged_params,
            policy_overrides=policy_overrides,
            source_versions=block_source_versions,
            evaluated_sources=evaluated_sources,
            extra_ops_by_source=extra_ops_by_source,
            org_match_scope=org_scope,
        )

    param_conflicts = _detect_parameter_kind_conflicts(canvas_params_by_id)
    _assert_no_conflicting_runtime_parameters(runtime_values=payload.parameter_values, conflicts=param_conflicts)
    for task in prepared_tasks.values():
        _validate_block_parameter_types(
            task.parameters_declared,
            task.parameter_values,
            canvas_name=task.canvas_name,
            block_id=task.block.block_id,
        )

    config = get_active_config_store()
    business_rules = await _collect_business_rule_versions(
        db,
        canvas_versions_map=canvas_versions_map,
        plans=all_sub_plans,
    )
    rule_versions_snapshot: dict[str, Any] = {
        "auth_policy_revision": ctx.grants.policy_version,
        "platform_config_version": config.platform_version,
        "tenant_config_version": config.tenant_version(ctx.tenant_id),
        "min_group_size": analysis_limits(ctx).threshold,
        **business_rules,
    }

    # 2. 按 run ∩ export 精确交集执行所有数据块计算（未保护涉人明细会在此处抛 403 阻断发布）
    frozen_blocks: list[dto.RenderedReportBlock] = []
    block_run_ids: dict[str, str] = {}
    block_parameters: dict[str, dict[str, Scalar]] = {}
    for block in blocks:
        if block.block_type == "text":
            frozen_blocks.append(
                dto.RenderedReportBlock(
                    block_id=block.block_id,
                    block_type=block.block_type,
                    title=block.title,
                    status="ok",
                    content=block.content,
                    conclusion_category=block.conclusion_category,
                    evidence_note=block.evidence_note,
                )
            )
            continue
        if block.block_type == "image":
            frozen_blocks.append(
                dto.RenderedReportBlock(
                    block_id=block.block_id,
                    block_type=block.block_type,
                    title=block.title,
                    status="ok",
                    image_file_id=block.image_file_id,
                    image_alt=block.image_alt,
                    image_caption=block.image_caption,
                    evidence_note=block.evidence_note,
                )
            )
            continue
        if block.block_type == "ai_conclusion" and block.canvas_id is None:
            frozen_blocks.append(_render_unbound_ai_conclusion_block(block))
            continue

        task = prepared_tasks[block.block_id]
        assert block.node_id is not None
        block_run_id = uuid4()
        target_state, visible_frame = await export_service._execute_target_node_full(
            ctx,
            db,
            platform,
            plan=task.sub_plan,
            parameters=task.parameters_declared,
            parameter_values=task.parameter_values,
            node_id=block.node_id,
            port=block.port,
            run_id=block_run_id,
            canvas_id=task.canvas_id,
            canvas_version=task.canvas_version,
            project_id=task.canvas_project_id,
            recipe=task.canvas_is_recipe,
            box=box,
            settings=settings,
            clock=clock,
            policy_overrides=task.policy_overrides,
        )
        block_run_ids[block.block_id] = str(block_run_id)
        block_parameters[block.block_id] = dict(task.parameter_values)
        frozen_blocks.append(
            _build_executed_report_block(
                block=block,
                task=task,
                run_id=block_run_id,
                target_state=target_state,
                visible_frame=visible_frame,
            )
        )

    # 3. 结束任何只读会话残余，进入 P->T 写守卫二次核验编辑权、乐观锁与来源授权未漂移，原子落盘不可变快照
    if db.in_transaction():
        await db.rollback()
    if platform.in_transaction():
        await platform.rollback()

    ctx = (
        await enter_tenant_write_guard(ctx, platform, db, required_permission=ANALYSIS_CANVAS_MANAGE, clock=clock)
    ).ctx
    live_account_id, live_employee_id = _require_report_employee(ctx)
    if live_account_id != actor_account_id or live_employee_id != actor_employee_id:
        raise AppError(ErrorCode.PERMISSION_DENIED, "发布账号与当前员工身份不一致")
    require_permission(ctx, ANALYSIS_CANVAS_READ)
    require_permission(ctx, ANALYSIS_CANVAS_EXECUTE)
    await _verify_employee_account_binding(db, account_id=live_account_id, employee_id=live_employee_id)

    live_report = await db.get(AnalysisReport, report_id_val, with_for_update=True)
    if live_report is None:
        raise AppError(ErrorCode.NOT_FOUND, "分析报告不存在")
    live_rep_caps = await evaluate_report_capabilities(ctx, db, live_report)
    if not live_rep_caps.can_view:
        raise AppError(ErrorCode.NOT_FOUND, "分析报告不存在")
    if not live_rep_caps.can_edit or not live_rep_caps.can_run or not live_rep_caps.can_export:
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "当前角色、分享权限或项目归档状态不允许运行并封版发布该分析报告",
            detail={"reason": "report_publish_denied"},
        )
    if live_report.version != report_version_val:
        raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "分析报告已变更，请刷新后重试")

    # 防 TOCTOU 二次复核：确认所有画布版本与来源 run ∩ export / code / combine / org_match 权限均未收窄或撤销
    for cid, expected_cver in canvas_versions_map.items():
        live_canvas = await db.get(AnalysisCanvas, cid)
        live_c_access = await canvas_access(ctx, db, live_canvas) if live_canvas is not None else None
        if live_canvas is None or live_c_access is None or not live_c_access.can_run or not live_c_access.can_export:
            raise AppError(ErrorCode.PERMISSION_DENIED, "关联画布访问或导出权限已变更，请重试")
        if live_canvas.version != expected_cver:
            raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "关联画布已更新，请重新发布静态快照")

    for (_cid, ds_id), (src_project_id, orig_eval, extra_ops) in baseline_sources_by_key.items():
        ds = await db.get(AnalysisDataset, ds_id)
        if ds is None:
            raise AppError(ErrorCode.PERMISSION_DENIED, "依赖来源数据集已失效，请重试")
        await scope_verify.reverify_consumed_source_before_commit(
            ctx,
            db,
            dataset=ds,
            orig_eval=orig_eval,
            project_id=src_project_id,
            require_export_operation=True,
            extra_operations=extra_ops,
        )

    for org_scope in org_match_scopes:
        covers_org, _ = await scope_verify.org_match_scope_status(ctx, db, {"org_match_scope": org_scope})
        if not covers_org:
            raise AppError(ErrorCode.PERMISSION_DENIED, "组织匹配可见范围已收窄，请重试")

    publish_version = live_report.latest_published_version + 1
    published_at = read_clock(clock)
    frozen_blocks_json = [blk.model_dump(mode="json") for blk in frozen_blocks]
    evidence_json: dict[str, Any] = {
        "schema_version": 1,
        "report_id": str(live_report.id),
        "report_version": live_report.version,
        "publish_version": publish_version,
        "project_id": str(report_project_id) if report_project_id else None,
        "parameter_values": dict(payload.parameter_values),
        "block_parameters": block_parameters,
        "block_run_ids": block_run_ids,
        "canvases": canvas_meta,
        "sources": source_evidence_entries,
        "images": frozen_images_evidence,
        "brand_style": brand_style_evidence,
        "rule_versions": rule_versions_snapshot,
        "org_match_scopes": org_match_scopes,
        "published_at": published_at.isoformat(),
    }
    snapshot_sha256 = _compute_snapshot_sha256(
        report_id=live_report.id,
        publish_version=publish_version,
        title=report_title,
        publish_note=payload.publish_note,
        frozen_blocks_json=frozen_blocks_json,
        evidence_json=evidence_json,
    )

    snapshot = AnalysisReportSnapshot(
        id=uuid4(),
        report_id=live_report.id,
        publish_version=publish_version,
        publish_note=payload.publish_note,
        title=report_title,
        frozen_blocks_json=frozen_blocks_json,
        evidence_json=evidence_json,
        snapshot_sha256=snapshot_sha256,
        published_by_account_id=live_account_id,
        published_by_employee_id=live_employee_id,
        published_at=published_at,
    )
    db.add(snapshot)
    live_report.latest_published_version = publish_version
    live_report.updated_at = published_at
    await db.flush()

    await write_tenant_audit(
        db,
        action=TenantAuditAction.ANALYSIS_REPORT_PUBLISH,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=live_account_id,
        actor_employee_id=live_employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="analysis_report_snapshot",
        target_id=snapshot.id,
        detail={
            "report_id": str(live_report.id),
            "publish_version": publish_version,
            "snapshot_sha256": snapshot_sha256,
            "title": report_title,
        },
    )
    await db.commit()

    return dto.ReportSnapshotDetail(
        id=snapshot.id,
        report_id=snapshot.report_id,
        publish_version=snapshot.publish_version,
        publish_note=snapshot.publish_note,
        title=snapshot.title,
        snapshot_sha256=snapshot.snapshot_sha256,
        published_by_account_id=snapshot.published_by_account_id,
        published_by_employee_id=snapshot.published_by_employee_id,
        published_at=snapshot.published_at,
        brand_style=_brand_style_from_evidence(evidence_json),
        frozen_blocks=frozen_blocks,
        evidence=evidence_json,
    )


async def list_report_snapshots(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    report_id: UUID,
) -> dto.ReportSnapshotList:
    """列出某分析报告的全部历史静态发布快照摘要（不含业务行数值）。"""
    _require_report_employee(ctx)
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)
    require_permission(ctx, ANALYSIS_CANVAS_READ)

    report = await db.get(AnalysisReport, report_id)
    if report is None:
        raise AppError(ErrorCode.NOT_FOUND, "分析报告不存在")
    can_read, _can_edit = await _evaluate_report_access(ctx, db, report)
    if not can_read:
        raise AppError(ErrorCode.NOT_FOUND, "分析报告不存在")

    rows = (
        await db.scalars(
            sa.select(AnalysisReportSnapshot)
            .where(AnalysisReportSnapshot.report_id == report_id)
            .order_by(AnalysisReportSnapshot.publish_version.desc())
        )
    ).all()
    items = [
        dto.ReportSnapshotSummary(
            id=row.id,
            report_id=row.report_id,
            publish_version=row.publish_version,
            publish_note=row.publish_note,
            title=row.title,
            snapshot_sha256=row.snapshot_sha256,
            published_by_account_id=row.published_by_account_id,
            published_by_employee_id=row.published_by_employee_id,
            published_at=row.published_at,
        )
        for row in rows
    ]
    return dto.ReportSnapshotList(report_id=report_id, items=items)


async def _load_and_verify_snapshot_live_access(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    report_id: UUID,
    publish_version: int,
    require_export: bool,
) -> tuple[TenantContext, AnalysisReportSnapshot]:
    """加载静态报告快照并按当前查看者实时权限逐来源复核（任一撤权/降权/范围收窄立即抛 403）。"""
    _require_report_employee(ctx)
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)

    if not has_permission(ctx, ANALYSIS_CANVAS_READ):
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "当前账号缺少分析查看权限，禁止访问静态报告快照",
            detail={"reason": "canvas_read_revoked"},
        )

    report = await db.get(AnalysisReport, report_id)
    if report is None:
        raise AppError(ErrorCode.NOT_FOUND, "分析报告不存在")

    snapshot = await db.scalar(
        sa.select(AnalysisReportSnapshot).where(
            AnalysisReportSnapshot.report_id == report_id,
            AnalysisReportSnapshot.publish_version == publish_version,
        )
    )
    if snapshot is None:
        raise AppError(ErrorCode.NOT_FOUND, "指定版本的静态报告快照不存在")

    # 1. 复核报告读权/导出权（含项目成员与细粒度内部分享）
    rep_caps = await evaluate_report_capabilities(ctx, db, report)
    if not rep_caps.can_view:
        if report.project_id is not None:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "您已失去该分析项目的访问权限，禁止访问静态报告快照",
                detail={"reason": "project_access_revoked"},
            )
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "您无权访问该独立分析报告的静态快照",
            detail={"reason": "report_access_revoked"},
        )
    if require_export and not rep_caps.can_export:
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "当前分享权限未开放导出该静态报告快照",
            detail={"reason": "report_export_denied"},
        )

    # 2. 复核冻结证据完整性与逐来源实时数据权限（run / run ∩ export + code/combine + 字段级别 + 行级范围）
    ev = snapshot.evidence_json or {}
    snap_sources = ev.get("sources")
    if not isinstance(snap_sources, list):
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "静态报告快照缺少完整来源权限依据，已拒绝访问",
            detail={"reason": "missing_source_evidence"},
        )

    frozen_blocks = snapshot.frozen_blocks_json or []
    has_canvas_blocks = any(isinstance(b, Mapping) and b.get("canvas_id") is not None for b in frozen_blocks)
    if has_canvas_blocks and not snap_sources:
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "静态报告快照包含画布数据块但缺少来源证据，已拒绝访问",
            detail={"reason": "missing_source_evidence"},
        )

    checked_canvas_shared: dict[UUID, bool] = {}
    checked_project_ids: set[UUID] = set()
    if report.project_id is not None:
        checked_project_ids.add(report.project_id)

    async def _check_snapshot_canvas_access(cid: UUID) -> bool:
        if cid in checked_canvas_shared:
            return checked_canvas_shared[cid]
        cv = await db.get(AnalysisCanvas, cid)
        shared_ok = False
        if cv is not None:
            cv_caps = await canvas_access(ctx, db, cv)
            if not cv_caps.can_view:
                raise AppError(
                    ErrorCode.PERMISSION_DENIED,
                    "您对静态快照关联画布的访问权限已撤销，禁止访问",
                    detail={"reason": "canvas_access_revoked"},
                )
            if require_export and not cv_caps.can_export:
                raise AppError(
                    ErrorCode.PERMISSION_DENIED,
                    "当前分享权限未开放导出该静态快照关联的画布成果",
                    detail={"reason": "canvas_export_denied"},
                )
            shared_ok = cv_caps.via_internal_share
        checked_canvas_shared[cid] = shared_ok
        return shared_ok

    for raw_blk in snapshot.frozen_blocks_json or []:
        if isinstance(raw_blk, Mapping) and raw_blk.get("canvas_id") is not None:
            try:
                blk_cid = UUID(str(raw_blk["canvas_id"]))
            except ValueError:
                raise AppError(
                    ErrorCode.PERMISSION_DENIED,
                    "静态报告快照块关联画布标识无效，已拒绝访问",
                    detail={"reason": "invalid_source_evidence"},
                ) from None
            await _check_snapshot_canvas_access(blk_cid)

    for snap_src in snap_sources:
        if not isinstance(snap_src, Mapping) or not snap_src.get("dataset_id"):
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "静态报告快照来源依据损坏，已拒绝访问",
                detail={"reason": "invalid_source_evidence"},
            )
        try:
            ds_id = UUID(str(snap_src["dataset_id"]))
            src_canvas_id = UUID(str(snap_src["canvas_id"])) if snap_src.get("canvas_id") else None
            src_project_id = UUID(str(snap_src["canvas_project_id"])) if snap_src.get("canvas_project_id") else None
        except ValueError:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "静态报告快照来源标识无效，已拒绝访问",
                detail={"reason": "invalid_source_evidence"},
            ) from None

        canvas_shared_ok = await _check_snapshot_canvas_access(src_canvas_id) if src_canvas_id is not None else False

        if src_project_id is not None and src_project_id not in checked_project_ids:
            src_proj = await evaluate_project_access(db, ctx=ctx, project_id=src_project_id)
            if not src_proj.can_read and not canvas_shared_ok:
                raise AppError(
                    ErrorCode.PERMISSION_DENIED,
                    "您已失去静态快照引用来源所属项目的访问权限，禁止访问",
                    detail={"reason": "source_project_access_revoked"},
                )
            checked_project_ids.add(src_project_id)

        ds = await db.get(AnalysisDataset, ds_id)
        if ds is None:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "静态快照依赖的来源数据集已失效，无法完成权限复核",
                detail={"reason": "source_unavailable", "dataset_id": str(ds_id)},
            )

        pinned_derived_ver = scope_verify.parse_positive_int(snap_src.get("input_version"))
        if snap_src.get("kind") == "derived" and pinned_derived_ver is None:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "静态报告快照缺少派生数据集历史快照版本依据，已拒绝访问",
                detail={"reason": "missing_derived_snapshot_version", "dataset_id": str(ds_id)},
            )

        evaluated, denied_reason = await scope_verify.evaluate_source_for_export(
            ctx,
            db,
            ds,
            project_id=src_project_id,
            require_export_operation=require_export,
            derived_snapshot_version=pinned_derived_ver,
            require_pinned_derived_snapshot=True,
        )
        if evaluated is None:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "您对静态快照依赖来源数据集的权限已撤销或不足，禁止访问",
                detail={"reason": denied_reason or "source_permission_revoked", "dataset_id": str(ds_id)},
            )

        # 字段级别防降权校验（plain -> mask/hide 或 mask -> hide 一律拒绝）
        snap_field_levels = snap_src.get("field_levels") or {}
        if isinstance(snap_field_levels, Mapping):
            for col, raw_snap_lvl in snap_field_levels.items():
                snap_lvl = FieldPolicyLevel(str(raw_snap_lvl))
                if snap_lvl is FieldPolicyLevel.HIDE:
                    continue
                cur_lvl = evaluated.field_levels.get(str(col), FieldPolicyLevel.HIDE)
                if not is_field_level_at_least(cur_lvl, snap_lvl):
                    raise AppError(
                        ErrorCode.PERMISSION_DENIED,
                        "静态快照包含的字段权限已降级或隐藏，禁止继续访问",
                        detail={"reason": "field_policy_degraded", "dataset_id": str(ds_id)},
                    )

        # 行级范围与逐行字段绑定防收窄校验
        snap_scope_detail = snap_src.get("row_scope_detail")
        if not isinstance(snap_scope_detail, Mapping) or not scope_verify.is_row_scope_at_least(
            evaluated.row_scope_detail, snap_scope_detail
        ):
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "您的数据访问范围已收窄，无权访问该静态报告快照",
                detail={"reason": "row_scope_narrowed", "dataset_id": str(ds_id)},
            )

        # 额外操作授权（code / combine）及覆盖范围校验
        raw_req_ops = snap_src.get("required_operations") or []
        extra_ops = tuple(sorted(str(op) for op in raw_req_ops if str(op) in {"code", "combine"}))
        if extra_ops:
            op_ok, op_reason = await scope_verify.verify_extra_operations_cover_scope(
                ctx,
                db,
                ds,
                definition=evaluated.definition,
                project_id=src_project_id,
                extra_operations=extra_ops,
                baseline_scope_detail=snap_scope_detail,
                uses_legacy_object_grants=evaluated.policy_access.uses_legacy_object_grants,
            )
            if not op_ok:
                raise AppError(
                    ErrorCode.PERMISSION_DENIED,
                    "来源数据集所需的代码或组合授权已撤销或收窄，禁止访问该静态报告快照",
                    detail={"reason": op_reason or "operation_revoked", "dataset_id": str(ds_id)},
                )

    # 3. 复核 Q56 组织匹配范围未收窄
    org_scopes = ev.get("org_match_scopes") or []
    if isinstance(org_scopes, list):
        for org_scope in org_scopes:
            if isinstance(org_scope, Mapping) and org_scope.get("has_org_match"):
                covers_org, _ = await scope_verify.org_match_scope_status(ctx, db, {"org_match_scope": org_scope})
                if not covers_org:
                    raise AppError(
                        ErrorCode.PERMISSION_DENIED,
                        "您的组织匹配可见范围已收窄，禁止访问该静态报告快照",
                        detail={"reason": "org_match_scope_narrowed"},
                    )

    return ctx, snapshot


async def _commit_report_snapshot_read_denial(
    ctx: TenantContext,
    db: AsyncSession,
    *,
    report_id: UUID,
    publish_version: int,
    reason: str,
    denied_message: str,
) -> None:
    """静态报告快照查看拒绝时强制写入租户访问拒绝审计并在只读事务外独立提交。"""
    actor_account_id = ctx.account_id
    if ctx.is_support_session or actor_account_id is None:
        return
    await db.rollback()
    await write_tenant_audit(
        db,
        action=TenantAuditAction.ANALYSIS_REPORT_SNAPSHOT_READ,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=actor_account_id,
        actor_employee_id=ctx.employee_id,
        outcome=TenantAuditOutcome.DENIED,
        denied_reason=denied_message,
        target_type="analysis_report_snapshot",
        target_id=report_id,
        detail={
            "report_id": str(report_id),
            "publish_version": publish_version,
            "snapshot_sha256": None,
            "reason": reason,
        },
    )
    await db.commit()


async def get_report_snapshot(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    report_id: UUID,
    publish_version: int,
) -> dto.ReportSnapshotDetail:
    """按发布版本读取不可变静态报告快照（零漂移 + 强制逐来源历史快照血缘实时复核 + 放行与拒绝必审）。"""
    try:
        fresh_ctx, snapshot = await _load_and_verify_snapshot_live_access(
            ctx,
            db,
            platform,
            report_id=report_id,
            publish_version=publish_version,
            require_export=False,
        )
    except AppError as exc:
        if exc.code is ErrorCode.PERMISSION_DENIED:
            await _commit_report_snapshot_read_denial(
                ctx,
                db,
                report_id=report_id,
                publish_version=publish_version,
                reason=str((exc.detail or {}).get("reason") or "permission_denied"),
                denied_message=exc.message,
            )
        raise

    frozen_blocks = [
        dto.normalize_rendered_ai_conclusion_for_view(dto.RenderedReportBlock.model_validate(b))
        for b in (snapshot.frozen_blocks_json or [])
    ]
    detail = dto.ReportSnapshotDetail(
        id=snapshot.id,
        report_id=snapshot.report_id,
        publish_version=snapshot.publish_version,
        publish_note=snapshot.publish_note,
        title=snapshot.title,
        snapshot_sha256=snapshot.snapshot_sha256,
        published_by_account_id=snapshot.published_by_account_id,
        published_by_employee_id=snapshot.published_by_employee_id,
        published_at=snapshot.published_at,
        brand_style=_brand_style_from_evidence(snapshot.evidence_json),
        frozen_blocks=frozen_blocks,
        evidence=dict(snapshot.evidence_json or {}),
    )

    actor_account_id = fresh_ctx.require_human_account_id("分析报告仅限本租户员工查看")
    await db.rollback()
    await write_tenant_audit(
        db,
        action=TenantAuditAction.ANALYSIS_REPORT_SNAPSHOT_READ,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=actor_account_id,
        actor_employee_id=fresh_ctx.employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="analysis_report_snapshot",
        target_id=detail.report_id,
        detail={
            "report_id": str(detail.report_id),
            "publish_version": detail.publish_version,
            "snapshot_sha256": detail.snapshot_sha256,
            "reason": None,
        },
    )
    await db.commit()
    return detail


async def _commit_report_export_denial(
    ctx: TenantContext,
    db: AsyncSession,
    *,
    report_id: UUID,
    publish_version: int,
    export_format: dto.ReportExportFormat,
    reason: str,
    denied_message: str,
) -> None:
    """静态报告快照导出拒绝时强制写入租户访问拒绝审计并独立提交。"""
    actor_account_id = ctx.account_id
    if ctx.is_support_session or actor_account_id is None:
        return
    await db.rollback()
    await write_tenant_audit(
        db,
        action=TenantAuditAction.ANALYSIS_REPORT_EXPORT,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=actor_account_id,
        actor_employee_id=ctx.employee_id,
        outcome=TenantAuditOutcome.DENIED,
        denied_reason=denied_message,
        target_type="analysis_report_snapshot",
        target_id=report_id,
        detail={
            "report_id": str(report_id),
            "publish_version": publish_version,
            "export_format": export_format.value,
            "snapshot_sha256": None,
            "file_size_bytes": None,
            "reason": reason,
        },
    )
    await db.commit()


async def export_report_snapshot(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    report_id: UUID,
    publish_version: int,
    export_format: str | dto.ReportExportFormat,
    clock: UtcClock,
    storage_root: Path | None = None,
    settings: Settings | None = None,
) -> Response:
    """导出不可变静态报告快照（HTML/Markdown/JSON/PDF/Word/PPT）：强制核验 run ∩ export + 图片完整性，必写审计。"""
    fmt_str = export_format.value if isinstance(export_format, dto.ReportExportFormat) else str(export_format).lower()
    try:
        resolved_fmt = dto.ReportExportFormat(fmt_str)
    except ValueError:
        raise AppError(ErrorCode.VALIDATION_FAILED, f"不支持的静态报告导出格式：{export_format}") from None

    try:
        fresh_ctx, snapshot = await _load_and_verify_snapshot_live_access(
            ctx,
            db,
            platform,
            report_id=report_id,
            publish_version=publish_version,
            require_export=True,
        )
    except AppError as exc:
        if exc.code is ErrorCode.PERMISSION_DENIED:
            await _commit_report_export_denial(
                ctx,
                db,
                report_id=report_id,
                publish_version=publish_version,
                export_format=resolved_fmt,
                reason=str((exc.detail or {}).get("reason") or "permission_denied"),
                denied_message=exc.message,
            )
        raise

    now = read_clock(clock)
    watermark_text = await export_service._load_watermark_text(fresh_ctx, db, platform, exported_at=now)

    snap_report_id = snapshot.report_id
    snap_version = snapshot.publish_version
    snap_title = snapshot.title
    snap_publish_note = snapshot.publish_note
    snap_published_at = snapshot.published_at
    snap_sha = snapshot.snapshot_sha256
    snap_evidence = dict(snapshot.evidence_json or {})
    embedded_images: dict[str, tuple[str, bytes]] = {}
    if storage_root is not None:
        raw_images_ev = snap_evidence.get("images")
        if isinstance(raw_images_ev, list):
            for img_ev in raw_images_ev:
                if not isinstance(img_ev, Mapping) or not img_ev.get("file_id"):
                    continue
                img_uuid = UUID(str(img_ev["file_id"]))
                raw_bytes = await files_service.read_bound_file_bytes(
                    db,
                    tenant_id=fresh_ctx.tenant_id,
                    file_id=img_uuid,
                    object_type=report_assets.REPORT_IMAGE_OBJECT_TYPE,
                    object_id=str(snap_report_id),
                    storage_root=storage_root,
                )
                expected_sha = img_ev.get("sha256")
                if (
                    not isinstance(expected_sha, str)
                    or len(expected_sha) != 64
                    or not hmac.compare_digest(hashlib.sha256(raw_bytes).hexdigest(), expected_sha.lower())
                ):
                    raise AppError(ErrorCode.INTERNAL_ERROR, "静态报告快照图片完整性校验失败")
                mime = str(img_ev.get("mime_type") or "image/png")
                embedded_images[str(img_uuid)] = (mime, raw_bytes)
        raw_brand = snap_evidence.get("brand_style")
        if isinstance(raw_brand, Mapping) and raw_brand.get("logo_file_id"):
            with contextlib.suppress(ValueError, AppError):
                logo_uuid = UUID(str(raw_brand["logo_file_id"]))
                logo_bytes = await files_service.read_bound_file_bytes(
                    db,
                    tenant_id=fresh_ctx.tenant_id,
                    file_id=logo_uuid,
                    object_type=report_assets.REPORT_BRAND_OBJECT_TYPE,
                    object_id=report_assets.REPORT_BRAND_OBJECT_ID,
                    storage_root=storage_root,
                )
                expected_logo_sha = raw_brand.get("logo_sha256")
                if (
                    isinstance(expected_logo_sha, str)
                    and len(expected_logo_sha) == 64
                    and hmac.compare_digest(hashlib.sha256(logo_bytes).hexdigest(), expected_logo_sha.lower())
                ):
                    embedded_images[f"brand_logo:{logo_uuid}"] = (
                        str(raw_brand.get("logo_mime_type") or "image/png"),
                        logo_bytes,
                    )

    normalized_export_blocks = [
        dto.normalize_rendered_ai_conclusion_for_view(dto.RenderedReportBlock.model_validate(b)).model_dump(mode="json")
        for b in (snapshot.frozen_blocks_json or [])
    ]
    # 渲染 PDF/Word/PPT 可能调用独立渲染服务，先结束只读数据库快照避免长事务占连接
    await db.rollback()

    content_bytes, media_type = await export_formats.render_report_snapshot_export_async(
        resolved_fmt,
        report_id=snap_report_id,
        title=snap_title,
        publish_version=snap_version,
        publish_note=snap_publish_note,
        snapshot_sha256=snap_sha,
        published_at=snap_published_at,
        watermark_text=watermark_text,
        frozen_blocks=normalized_export_blocks,
        evidence_payload=snap_evidence,
        exported_at=now,
        embedded_images=embedded_images,
        settings=settings,
    )

    # 异步渲染类导出在交付前执行二次实时权限复核，防止渲染期间撤权后交付旧字节
    if resolved_fmt in {dto.ReportExportFormat.PDF, dto.ReportExportFormat.DOCX, dto.ReportExportFormat.PPTX}:
        try:
            fresh_ctx, _ = await _load_and_verify_snapshot_live_access(
                ctx,
                db,
                platform,
                report_id=report_id,
                publish_version=publish_version,
                require_export=True,
            )
        except AppError as exc:
            if exc.code is ErrorCode.PERMISSION_DENIED:
                await _commit_report_export_denial(
                    ctx,
                    db,
                    report_id=report_id,
                    publish_version=publish_version,
                    export_format=resolved_fmt,
                    reason=str((exc.detail or {}).get("reason") or "permission_denied"),
                    denied_message=exc.message,
                )
            raise
        await db.rollback()

    # 落库访问审计，审计提交成功后再交付文件字节（遵循 05-权限系统.md 导出必审铁律）
    actor_account_id = fresh_ctx.require_human_account_id("分析报告仅限本租户员工导出")
    await write_tenant_audit(
        db,
        action=TenantAuditAction.ANALYSIS_REPORT_EXPORT,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=actor_account_id,
        actor_employee_id=fresh_ctx.employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="analysis_report_snapshot",
        target_id=snap_report_id,
        detail={
            "report_id": str(snap_report_id),
            "publish_version": snap_version,
            "export_format": resolved_fmt.value,
            "snapshot_sha256": snap_sha,
            "file_size_bytes": len(content_bytes),
            "reason": None,
        },
    )
    await db.commit()

    ext = export_formats.file_extension_for_export_format(resolved_fmt)
    raw_name = f"{snap_title}_v{snap_version}.{ext}"
    clean_name, _ = files_service.sanitize_attachment_filename(raw_name)
    ascii_fallback = f"report_{snap_report_id.hex[:8]}_v{snap_version}.{ext}"

    return Response(
        content=content_bytes,
        status_code=200,
        media_type=media_type,
        headers={
            "Content-Disposition": export_service._build_content_disposition(clean_name, ascii_fallback=ascii_fallback),
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
        },
    )


__all__ = [
    "append_finding_to_report",
    "create_report",
    "delete_report",
    "download_report_image",
    "download_staged_report_image",
    "export_report_snapshot",
    "get_report",
    "get_report_snapshot",
    "list_report_snapshots",
    "list_reports",
    "publish_static_report",
    "render_dynamic_report",
    "update_report",
    "upload_report_image",
]
