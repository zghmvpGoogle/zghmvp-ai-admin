"""显式派生数据集快照物化、上游血缘撤权复核与跨资产影响面分析服务（P2-03 / #338，Q14 / Q15）。

严格安全底线：
1. 严禁含临时零落盘输入（ExcelNode）的子图保存为派生数据集（422 temp_excel_not_derivable）；
2. 严禁保存未保护汇总的涉人明细（person_key is not None -> 403）或触发小样本保护抑制的结果；
3. 按调用者实时权限经隔离执行全量物化为 Parquet，经 files_service.store_generated 落盘计配额并写审计；
4. 默认显式五级策略仅授予创建者本人 read/run/edit/export 且模型默认 none，绝不默认全租户可读；
5. 每次读取派生数据集（load_derived_dataset_frame）前强制重验血缘中全部上游来源的实时 run、行范围、
   字段级别、combine/code 与组织匹配范围，任一上游已删除或撤权立即拒绝（403 PERMISSION_DENIED）；
6. 血缘与影响面分析严格过滤调用者无权查看的私有项目画布、派生数据集、仪表盘与分析报告。

不注册为 AI 工具：显式物化派生数据集与快照刷新涉及数据持久化落盘、配额扣减与策略创建，仅由受控人工接口触发。
"""

from __future__ import annotations

import hashlib
import io
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import polars as pl
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import TenantAuditAction, TenantContext, write_tenant_audit
from app.auth.analysis_access import (
    evaluate_dataset_access,
    evaluate_project_access,
    list_accessible_project_ids,
)
from app.auth.authorization import align_read_grants_to_snapshot
from app.auth.guard import UtcClock, enter_tenant_write_guard, read_clock
from app.auth.object_access import check_object_access
from app.auth.permissions import (
    ANALYSIS_CANVAS_EXECUTE,
    ANALYSIS_CANVAS_READ,
    ANALYSIS_DATASET_MANAGE,
    ANALYSIS_DATASET_READ,
)
from app.auth.tenant_audit import TenantAuditActorType, TenantAuditOutcome
from app.core.errors import AppError, ErrorCode
from app.core.secret_box import SecretBox
from app.core.settings import Settings
from app.db.tenant.analysis import (
    AnalysisCanvas,
    AnalysisDashboard,
    AnalysisDataset,
    AnalysisDatasetPolicy,
    AnalysisDerivedRefreshMode,
    AnalysisDerivedSnapshot,
    AnalysisReport,
    CanvasDataset,
    DatasetModelAccessLevel,
    DatasetPolicyEffect,
    DatasetRowScopeMode,
    DatasetScopeMigrationStatus,
)
from app.db.tenant.files import FileCategory
from app.db.tenant.object_grants import ObjectGrantGranteeType
from app.engine.analytics.graph import Issue
from app.engine.analytics.nodes import DatasetNode, ExcelNode
from app.engine.analytics.plan import Parameter, State
from app.modules.analysis import export_service, scope_verify
from app.modules.analysis import phase2_assets_schemas as p2
from app.modules.analysis import schemas as dto
from app.modules.analysis.derived_storage import (
    DERIVED_BOUND_OBJECT_TYPE as DERIVED_BOUND_OBJECT_TYPE,
)
from app.modules.analysis.derived_storage import (
    _parse_derived_binding as _parse_derived_binding,
)
from app.modules.analysis.derived_storage import (
    load_derived_dataset_frame as load_derived_dataset_frame,
)
from app.modules.analysis.derived_storage import (
    release_all_derived_dataset_snapshots as release_all_derived_dataset_snapshots,
)
from app.modules.analysis.org_match_service import capture_org_match_scope
from app.modules.analysis.schedule_triggers import enqueue_source_update_schedules_in_tx
from app.modules.analysis.validation import (
    DATASET_OBJECT,
    all_columns_for_definition,
    canvas_access,
    has_permission,
    invalid_plan,
    require_permission,
    stored_plan,
)
from app.modules.analysis.versions_service import (
    check_dependencies_authorized,
    compute_canonical_plan_sha256,
    extract_dataset_ids_from_definition,
    extract_rule_versions_from_definition,
    parse_rule_versions_map,
)
from app.modules.files import service as files_service

logger = logging.getLogger(__name__)


def _all_columns_for_any_dataset(dataset: AnalysisDataset) -> list[str]:
    derived = _parse_derived_binding(dataset)
    if derived is not None:
        return list(derived.columns)
    definition = dto.DatasetDefinition.model_validate(dataset.definition)
    return all_columns_for_definition(definition)


def _derive_column_classifications(
    target_state: State,
    visible_frame: pl.DataFrame,
) -> tuple[dict[str, dto.Classification], dict[str, dto.FieldMeta]]:
    if visible_frame.width == 0:
        raise AppError(ErrorCode.VALIDATION_FAILED, "目标节点输出不包含任何有效列，无法保存为派生数据集")
    if visible_frame.width > 64:
        raise AppError(ErrorCode.VALIDATION_FAILED, "派生数据集输出列数不能超过 64 列")

    columns: dict[str, dto.Classification] = {}
    field_metadata: dict[str, dto.FieldMeta] = {}
    for col in visible_frame.columns:
        if col in {"suppressed", "persons"}:
            raise AppError(ErrorCode.VALIDATION_FAILED, f"目标节点输出列「{col}」与系统保护保留字冲突")
        if col in target_state.view.measures:
            role: dto.Classification = "measure"
        elif col in target_state.view.dimensions:
            role = "dimension"
        else:
            role = "measure" if visible_frame.schema[col].is_numeric() else "dimension"
        columns[col] = role
        field_metadata[col] = dto.FieldMeta(field_id=col, label=col, role=role)
    return columns, field_metadata


@dataclass(frozen=True, slots=True)
class _PreparedDerivation:
    canvas_id: UUID
    canvas_name: str
    canvas_version: int
    canvas_project_id: UUID | None
    target_project_id: UUID | None
    node_id: str
    port: str
    parameters: dict[str, Any]
    dep_dataset_ids: list[UUID]
    extra_ops_by_source: dict[UUID, tuple[str, ...]]
    evaluated_sources: list[scope_verify.EvaluatedSource]
    evaluated_by_id: dict[UUID, scope_verify.EvaluatedSource]
    rule_versions: dict[str, list[int]]
    plan_sha256: str
    org_match_scope: dict[str, Any]
    columns: dict[str, dto.Classification]
    field_metadata: dict[str, dto.FieldMeta]
    row_count: int
    parquet_bytes: bytes
    source_sha256: str


async def _prepare_and_execute_derivation(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    canvas: AnalysisCanvas,
    target_project_id: UUID | None,
    node_id: str,
    port: str,
    parameter_values: Mapping[str, Any],
    run_id: UUID,
    box: SecretBox,
    settings: Settings,
    clock: UtcClock,
) -> _PreparedDerivation:
    """在已建立的只读快照中校验目标子图与全部上游权限，并执行隔离全量计算与 Parquet 序列化。"""
    plan = stored_plan(canvas)
    sub_plan, graph = export_service._extract_target_subplan(plan, node_id)
    export_service._check_python_confirmed(canvas, sub_plan)
    target_node = next((n for n in graph.order if n.id == node_id), None)
    if target_node is None or port not in {p.name for p in target_node.info.outputs}:
        raise invalid_plan([Issue(code="unknown_output", node_id=node_id, port=port)])

    # 安全底线 1：严禁含未持久化临时表格输入（ExcelNode）的子图保存为派生数据集
    if any(isinstance(node, ExcelNode) for node in graph.order):
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "含未持久化临时表格输入，禁止保存为派生数据集，请先显式保存为持久化文件数据集",
            detail={"reason": "temp_excel_not_derivable"},
        )

    dep_dataset_ids = sorted({node.config.dataset_id for node in graph.order if isinstance(node, DatasetNode)})
    if not dep_dataset_ids:
        raise AppError(ErrorCode.VALIDATION_FAILED, "目标子图缺少有效的持久化数据来源")

    extra_ops_by_source = export_service._required_extra_operations_by_source(graph)
    evaluated_sources: list[scope_verify.EvaluatedSource] = []
    evaluated_by_id: dict[UUID, scope_verify.EvaluatedSource] = {}
    for ds_id in dep_dataset_ids:
        ds = await db.get(AnalysisDataset, ds_id)
        if ds is None:
            raise AppError(ErrorCode.PERMISSION_DENIED, "画布依赖的数据集不存在或不可用")
        evaluated, denied_reason = await scope_verify.evaluate_source_for_export(
            ctx,
            db,
            ds,
            project_id=canvas.project_id,
            require_export_operation=False,
        )
        if evaluated is None:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "缺少依赖来源数据集的运行权限，无法保存为派生数据集",
                detail={"dataset_id": str(ds_id), "reason": denied_reason or "run_denied"},
            )
        op_ok, op_reason = await scope_verify.verify_extra_operations_cover_scope(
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
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "依赖来源数据集缺少目标子图所需的组合或代码授权，无法保存为派生数据集",
                detail={"dataset_id": str(ds_id), "reason": op_reason or "operation_denied"},
            )
        evaluated_sources.append(evaluated)
        evaluated_by_id[ds_id] = evaluated

    parameters_declared = [Parameter.model_validate(p) for p in canvas.parameters]
    sub_plan_dict = sub_plan.model_dump(mode="json")
    rule_versions = extract_rule_versions_from_definition(sub_plan_dict)
    plan_sha256 = compute_canonical_plan_sha256(
        sub_plan_dict,
        [p.model_dump(mode="json") for p in parameters_declared],
    )
    org_match_scope = await capture_org_match_scope(
        ctx,
        db,
        graph,
        execution_permissions=(ANALYSIS_CANVAS_READ, ANALYSIS_CANVAS_EXECUTE),
    )

    canvas_id_val = canvas.id
    canvas_name = canvas.name
    canvas_version_val = canvas.version
    canvas_project_id = canvas.project_id
    canvas_is_recipe = canvas.is_recipe

    # 隔离执行全量计算（内部会结束只读快照，且强制拦截 person_key is not None）
    try:
        target_state, visible_frame = await export_service._execute_target_node_full(
            ctx,
            db,
            platform,
            plan=sub_plan,
            parameters=parameters_declared,
            parameter_values=dict(parameter_values),
            node_id=node_id,
            port=port,
            run_id=run_id,
            canvas_id=canvas_id_val,
            canvas_version=canvas_version_val,
            project_id=canvas_project_id,
            recipe=canvas_is_recipe,
            box=box,
            settings=settings,
            clock=clock,
            policy_overrides={src.dataset_id: src.policy_access for src in evaluated_sources},
        )
    except AppError as exc:
        if exc.code is ErrorCode.PERMISSION_DENIED and "涉人明细结果不可直接导出" in exc.message:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "涉人明细结果不可保存为派生数据集，请先添加保护汇总节点",
                detail={"reason": "person_detail_not_derivable"},
            ) from exc
        raise

    # 安全底线 2：二次防御涉人明细与小样本保护抑制
    if target_state.view.person_key is not None:
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "涉人明细结果不可保存为派生数据集，请先添加保护汇总节点",
            detail={"reason": "person_detail_not_derivable"},
        )
    if target_state.hidden:
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "目标节点结果触发小样本保护抑制，不可保存为派生数据集",
            detail={"reason": "small_group_suppressed"},
        )

    columns, field_metadata = _derive_column_classifications(target_state, visible_frame)
    parquet_buf = io.BytesIO()
    visible_frame.write_parquet(parquet_buf)
    parquet_bytes = parquet_buf.getvalue()
    source_sha256 = hashlib.sha256(parquet_bytes).hexdigest()

    return _PreparedDerivation(
        canvas_id=canvas_id_val,
        canvas_name=canvas_name,
        canvas_version=canvas_version_val,
        canvas_project_id=canvas_project_id,
        target_project_id=target_project_id,
        node_id=node_id,
        port=port,
        parameters=dict(parameter_values),
        dep_dataset_ids=dep_dataset_ids,
        extra_ops_by_source=extra_ops_by_source,
        evaluated_sources=evaluated_sources,
        evaluated_by_id=evaluated_by_id,
        rule_versions=rule_versions,
        plan_sha256=plan_sha256,
        org_match_scope=org_match_scope,
        columns=columns,
        field_metadata=field_metadata,
        row_count=visible_frame.height,
        parquet_bytes=parquet_bytes,
        source_sha256=source_sha256,
    )


def _build_lineage_json(prepared: _PreparedDerivation, *, now: datetime) -> dict[str, Any]:
    upstream_required_operations: dict[str, list[str]] = {
        str(src.dataset_id): sorted({"run", *prepared.extra_ops_by_source.get(src.dataset_id, ())})
        for src in prepared.evaluated_sources
    }
    sources = [
        {
            "dataset_id": str(src.dataset_id),
            "name": src.dataset_name,
            "kind": src.definition.kind,
            "dataset_version": src.dataset_version,
            "input_version": (
                src.definition.file.input_version
                if src.definition.file
                else (src.definition.derived.snapshot_version if src.definition.derived else None)
            ),
            "active_batch_sha256s": list(src.active_batch_sha256s),
            "required_operations": upstream_required_operations[str(src.dataset_id)],
            "row_scope_mode": src.policy_access.row_scope_mode.value,
            "row_scope_signature": src.row_scope_signature,
            "row_scope_detail": src.row_scope_detail,
            "field_levels": {col: lvl.value for col, lvl in src.field_levels.items()},
        }
        for src in prepared.evaluated_sources
    ]
    return {
        "schema_version": 1,
        "source_canvas_id": str(prepared.canvas_id),
        "source_canvas_name": prepared.canvas_name,
        "source_canvas_version": prepared.canvas_version,
        "source_project_id": str(prepared.canvas_project_id) if prepared.canvas_project_id else None,
        "source_node_id": prepared.node_id,
        "source_port": prepared.port,
        "parameters": prepared.parameters,
        "dataset_ids": [str(did) for did in prepared.dep_dataset_ids],
        "rule_versions": prepared.rule_versions,
        "plan_sha256": prepared.plan_sha256,
        "upstream_required_operations": upstream_required_operations,
        "sources": sources,
        "org_match_scope": prepared.org_match_scope,
        "created_at": now.isoformat(),
    }


async def _recheck_live_sources_before_commit(
    ctx: TenantContext,
    db: AsyncSession,
    *,
    prepared: _PreparedDerivation,
    live_canvas: AnalysisCanvas,
) -> None:
    """写事务锁内二次确认上游来源权限与行/列范围未在计算期间撤权或收窄（TOCTOU 防护）。"""
    for ds_id in prepared.dep_dataset_ids:
        ds = await db.get(AnalysisDataset, ds_id)
        if ds is None:
            raise AppError(ErrorCode.PERMISSION_DENIED, "依赖来源数据集已失效，无法保存派生数据集")
        await scope_verify.reverify_consumed_source_before_commit(
            ctx,
            db,
            dataset=ds,
            orig_eval=prepared.evaluated_by_id[ds_id],
            project_id=live_canvas.project_id,
            require_export_operation=False,
            extra_operations=prepared.extra_ops_by_source.get(ds_id, ()),
        )
    if prepared.org_match_scope.get("has_org_match"):
        covers_org, _ = await scope_verify.org_match_scope_status(
            ctx, db, {"org_match_scope": prepared.org_match_scope}
        )
        if not covers_org:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "组织匹配可见范围已变更，请重试",
                detail={"reason": "org_match_scope_narrowed"},
            )


def _cleanup_uncommitted_snapshot_file(
    final_path: Path,
    *,
    dataset_id: UUID,
    snapshot_id: UUID,
    storage_key: str,
) -> None:
    """回滚清理未提交的派生快照物理文件；删除失败时记录 warning 告警，交由留存任务扫盘回收孤儿文件。"""
    try:
        final_path.unlink()
    except FileNotFoundError:
        return
    except OSError as exc:
        logger.warning(
            "派生快照回滚后清理未提交物理文件失败，已登记孤儿文件待留存扫盘回收",
            extra={
                "dataset_id": str(dataset_id),
                "snapshot_id": str(snapshot_id),
                "storage_key": storage_key,
                "orphan_file_pending_sweep": True,
                "error_type": type(exc).__name__,
            },
        )


async def create_derived_dataset(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    payload: p2.DerivedDatasetCreate,
    box: SecretBox,
    settings: Settings,
    clock: UtcClock,
) -> p2.DerivedDatasetChange:
    """从已保存画布的指定节点端口显式物化为持久派生数据集快照并写入血缘与默认五级策略。"""
    if ctx.is_support_session or ctx.is_service_account:
        raise AppError(ErrorCode.PERMISSION_DENIED, "派生数据集仅供本租户员工创建")
    actor_account_id = ctx.require_human_account_id("派生数据集仅供员工创建")
    require_permission(ctx, ANALYSIS_CANVAS_READ)
    require_permission(ctx, ANALYSIS_CANVAS_EXECUTE)
    require_permission(ctx, ANALYSIS_DATASET_READ)
    require_permission(ctx, ANALYSIS_DATASET_MANAGE)

    # 1. 一致性只读快照：核对画布、项目与上游授权
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)
    require_permission(ctx, ANALYSIS_CANVAS_READ)
    require_permission(ctx, ANALYSIS_CANVAS_EXECUTE)
    require_permission(ctx, ANALYSIS_DATASET_READ)
    require_permission(ctx, ANALYSIS_DATASET_MANAGE)

    canvas = await db.get(AnalysisCanvas, payload.canvas_id)
    if canvas is None:
        raise AppError(ErrorCode.NOT_FOUND, "画布不可用")
    c_access = await canvas_access(ctx, db, canvas)
    if not c_access.can_view:
        raise AppError(ErrorCode.NOT_FOUND, "画布不可用")
    if not c_access.can_run:
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "当前分享权限或项目角色无权运行该画布",
            detail={"reason": "canvas_run_denied"},
        )
    if not c_access.can_export:
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "当前分享权限未开放从该画布另存派生数据集",
            detail={"reason": "canvas_export_denied"},
        )
    if canvas.version != payload.canvas_version:
        raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "画布已变更，请刷新后重试")

    if canvas.project_id is not None and not c_access.via_internal_share:
        c_proj = await evaluate_project_access(db, ctx=ctx, project_id=canvas.project_id)
        if not c_proj.can_read:
            raise AppError(ErrorCode.NOT_FOUND, "画布不可用")
        if not c_proj.can_run:
            raise AppError(ErrorCode.PERMISSION_DENIED, "当前项目角色无权执行该画布")
        if payload.project_id is not None and payload.project_id != canvas.project_id:
            raise AppError(ErrorCode.PERMISSION_DENIED, "禁止跨项目从其他项目画布创建派生数据集")
        if c_proj.archived or not c_proj.can_edit_assets:
            raise AppError(ErrorCode.PERMISSION_DENIED, "当前项目角色或归档状态不允许创建派生数据集")
        target_project_id: UUID | None = canvas.project_id
    else:
        target_project_id = payload.project_id
        if target_project_id is not None:
            t_proj = await evaluate_project_access(db, ctx=ctx, project_id=target_project_id)
            if not t_proj.can_read:
                raise AppError(ErrorCode.NOT_FOUND, "目标分析项目不存在")
            if t_proj.archived or not t_proj.can_edit_assets:
                raise AppError(ErrorCode.PERMISSION_DENIED, "当前项目角色或归档状态不允许在目标项目中创建派生数据集")

    # 2. 隔离执行全量物化计算
    prepared = await _prepare_and_execute_derivation(
        ctx,
        db,
        platform,
        canvas=canvas,
        target_project_id=target_project_id,
        node_id=payload.node_id,
        port=payload.port,
        parameter_values=payload.parameters,
        run_id=payload.run_id,
        box=box,
        settings=settings,
        clock=clock,
    )

    # 3. 切入写事务守卫：二次确认权限未漂移 -> 落盘计配额 -> 写入数据集/快照/五级策略/审计
    ctx = (
        await enter_tenant_write_guard(ctx, platform, db, required_permission=ANALYSIS_DATASET_MANAGE, clock=clock)
    ).ctx
    require_permission(ctx, ANALYSIS_DATASET_READ)
    require_permission(ctx, ANALYSIS_CANVAS_READ)
    require_permission(ctx, ANALYSIS_CANVAS_EXECUTE)
    write_now = read_clock(clock)

    live_canvas = await db.get(AnalysisCanvas, payload.canvas_id)
    live_access = await canvas_access(ctx, db, live_canvas) if live_canvas is not None else None
    if live_canvas is None or live_access is None or not live_access.can_view:
        raise AppError(ErrorCode.NOT_FOUND, "画布不可用")
    if not live_access.can_run or not live_access.can_export:
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "来源画布运行或导出分享权限已变更，请重试",
            detail={"reason": "canvas_export_denied"},
        )
    if live_canvas.version != payload.canvas_version:
        raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "画布已变更，请刷新后重试")
    if target_project_id is not None:
        live_proj = await evaluate_project_access(db, ctx=ctx, project_id=target_project_id)
        if not live_proj.can_read:
            raise AppError(ErrorCode.NOT_FOUND, "目标分析项目不存在")
        if live_proj.archived or not live_proj.can_edit_assets:
            raise AppError(ErrorCode.PERMISSION_DENIED, "当前项目角色或归档状态不允许创建派生数据集")

    await _recheck_live_sources_before_commit(ctx, db, prepared=prepared, live_canvas=live_canvas)

    dataset_id = uuid4()
    snapshot_id = uuid4()
    lineage_json = _build_lineage_json(prepared, now=write_now)
    derived_binding = p2.DerivedBinding(
        columns=prepared.columns,
        field_metadata=prepared.field_metadata,
        snapshot_version=1,
        source_canvas_id=prepared.canvas_id,
        source_canvas_version=prepared.canvas_version,
        source_node_id=prepared.node_id,
        source_port=prepared.port,
        total_rows=prepared.row_count,
        refresh_mode=payload.refresh_mode,
        upstream_dataset_ids=prepared.dep_dataset_ids,
        rule_versions=prepared.rule_versions,
        plan_sha256=prepared.plan_sha256,
    )
    derived_definition = p2.DerivedDatasetDefinition(derived=derived_binding)

    final_path: Path | None = None
    stored_storage_key = ""
    commit_attempted = False
    try:
        stored_file, final_path = await files_service.store_generated(
            db,
            platform,
            tenant_id=ctx.tenant_id,
            category=FileCategory.BUSINESS_ATTACHMENT,
            owner_account_id=actor_account_id,
            owner_employee_id=ctx.employee_id,
            filename=f"derived_{dataset_id.hex[:8]}_v1.parquet",
            mime_type="application/vnd.apache.parquet",
            data=prepared.parquet_bytes,
            storage_root=settings.file_storage_root,
            bound_object_type=DERIVED_BOUND_OBJECT_TYPE,
            bound_object_id=str(dataset_id),
            now=write_now,
        )
        stored_storage_key = stored_file.storage_key

        dataset = AnalysisDataset(
            id=dataset_id,
            name=payload.name.strip(),
            owner_employee_id=ctx.employee_id,
            source_id=None,
            project_id=target_project_id,
            scope_migration_status=DatasetScopeMigrationStatus.MIGRATED_EQUIVALENT.value,
            definition=derived_definition.model_dump(mode="json"),
            version=1,
        )
        db.add(dataset)
        await db.flush()

        snapshot = AnalysisDerivedSnapshot(
            id=snapshot_id,
            dataset_id=dataset_id,
            snapshot_version=1,
            source_canvas_id=prepared.canvas_id,
            source_canvas_version=prepared.canvas_version,
            source_node_id=prepared.node_id,
            source_port=prepared.port,
            stored_file_id=stored_file.id,
            source_sha256=prepared.source_sha256,
            row_count=prepared.row_count,
            column_schema=dict(prepared.columns),
            lineage_json=lineage_json,
            refresh_mode=payload.refresh_mode.value,
            created_by_employee_id=ctx.employee_id,
            created_at=write_now,
        )
        db.add(snapshot)

        # 安全底线 5：默认显式五级策略仅授予创建者本人 read/run/edit/export，模型默认 none，绝不默认全租户可读
        db.add(
            AnalysisDatasetPolicy(
                id=uuid4(),
                dataset_id=dataset_id,
                project_id=target_project_id,
                grantee_type=ObjectGrantGranteeType.EMPLOYEE.value,
                grantee_id=ctx.employee_id,
                include_descendants=False,
                effect=DatasetPolicyEffect.ALLOW.value,
                row_scope_mode=DatasetRowScopeMode.ALL_ROWS.value,
                row_scope_config={},
                field_policies={},
                allowed_operations=["read", "run", "edit", "export"],
                model_access_level=DatasetModelAccessLevel.NONE.value,
                granted_by_employee_id=ctx.employee_id,
                granted_at=write_now,
            )
        )
        await db.flush()

        await write_tenant_audit(
            db,
            action=TenantAuditAction.ANALYSIS_DERIVED_DATASET_CREATE,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=actor_account_id,
            actor_employee_id=ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="analysis_dataset",
            target_id=dataset_id,
            detail={
                "dataset_id": str(dataset_id),
                "snapshot_version": 1,
                "canvas_id": str(prepared.canvas_id),
                "canvas_version": prepared.canvas_version,
                "node_id": prepared.node_id,
                "stored_file_id": str(stored_file.id),
                "row_count": prepared.row_count,
                "source_sha256": prepared.source_sha256,
            },
        )
        commit_attempted = True
        await db.commit()
    except BaseException:
        if not commit_attempted and final_path is not None:
            _cleanup_uncommitted_snapshot_file(
                final_path,
                dataset_id=dataset_id,
                snapshot_id=snapshot_id,
                storage_key=stored_storage_key,
            )
        elif commit_attempted and final_path is not None:
            logger.warning(
                "创建派生数据集提交结果不确定，已保守保留物理快照文件以防在途提交后悬空引用",
                extra={
                    "dataset_id": str(dataset_id),
                    "snapshot_id": str(snapshot_id),
                    "storage_key": stored_storage_key,
                    "orphan_file_pending_sweep": True,
                },
            )
        raise

    return p2.DerivedDatasetChange(
        id=dataset_id,
        version=1,
        snapshot_id=snapshot_id,
        snapshot_version=1,
        source_canvas_id=prepared.canvas_id,
        source_canvas_version=prepared.canvas_version,
        source_node_id=prepared.node_id,
        source_port=prepared.port,
        row_count=prepared.row_count,
        source_sha256=prepared.source_sha256,
        columns=prepared.columns,
        refresh_mode=payload.refresh_mode,
    )


async def refresh_derived_dataset(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    dataset_id: UUID,
    payload: p2.DerivedDatasetRefresh,
    box: SecretBox,
    settings: Settings,
    clock: UtcClock,
    before_commit_in_tx: Callable[[AsyncSession, p2.DerivedDatasetChange], Awaitable[None]] | None = None,
) -> p2.DerivedDatasetChange:
    """按最新源数据与来源画布重算并追加新 snapshot_version（保留历史快照与完整血缘）。"""
    if ctx.is_support_session or ctx.is_service_account:
        raise AppError(ErrorCode.PERMISSION_DENIED, "派生数据集仅供本租户员工刷新")
    actor_account_id = ctx.require_human_account_id("派生数据集仅供员工刷新")
    require_permission(ctx, ANALYSIS_CANVAS_READ)
    require_permission(ctx, ANALYSIS_CANVAS_EXECUTE)
    require_permission(ctx, ANALYSIS_DATASET_READ)
    require_permission(ctx, ANALYSIS_DATASET_MANAGE)

    # 1. 一致性只读快照：核对派生数据集、来源画布、项目与上游实时授权
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)
    require_permission(ctx, ANALYSIS_CANVAS_READ)
    require_permission(ctx, ANALYSIS_CANVAS_EXECUTE)
    require_permission(ctx, ANALYSIS_DATASET_READ)
    require_permission(ctx, ANALYSIS_DATASET_MANAGE)

    dataset = await db.get(AnalysisDataset, dataset_id)
    if dataset is None:
        raise AppError(ErrorCode.NOT_FOUND, "数据集不存在")
    binding = _parse_derived_binding(dataset)
    if binding is None:
        raise AppError(ErrorCode.VALIDATION_FAILED, "仅派生数据集支持快照刷新")

    if dataset.project_id is not None:
        proj = await evaluate_project_access(db, ctx=ctx, project_id=dataset.project_id)
        if not proj.can_read:
            raise AppError(ErrorCode.NOT_FOUND, "数据集不存在")
        if proj.archived or not proj.can_edit_assets:
            raise AppError(ErrorCode.PERMISSION_DENIED, "当前项目角色或归档状态不允许刷新派生数据集")
    elif dataset.owner_employee_id != ctx.employee_id:
        # BL-056：非所有者不得仅凭 ANALYSIS_DATASET_MANAGE 直接刷新他人私有独立派生数据集。
        derived_cols = list(binding.columns)
        read_access = await evaluate_dataset_access(
            db,
            ctx=ctx,
            dataset=dataset,
            target_project_id=None,
            required_operation="read",
            all_columns=derived_cols,
        )
        if not read_access.allowed:
            raise AppError(ErrorCode.NOT_FOUND, "数据集不存在")
        edit_access = await evaluate_dataset_access(
            db,
            ctx=ctx,
            dataset=dataset,
            target_project_id=None,
            required_operation="edit",
            all_columns=derived_cols,
        )
        if not edit_access.allowed:
            raise AppError(ErrorCode.PERMISSION_DENIED, "无权刷新他人私有独立派生数据集")

    if dataset.version != payload.expected_version:
        raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "数据集版本已变更，请刷新后重试")

    latest_snap = await db.scalar(
        sa.select(AnalysisDerivedSnapshot)
        .where(AnalysisDerivedSnapshot.dataset_id == dataset_id)
        .order_by(AnalysisDerivedSnapshot.snapshot_version.desc())
        .limit(1)
    )
    if latest_snap is None:
        raise AppError(ErrorCode.INTERNAL_ERROR, "派生数据集缺少基准快照记录")
    if latest_snap.source_canvas_id is None:
        raise AppError(ErrorCode.VALIDATION_FAILED, "来源画布已删除，无法刷新该派生数据集")

    canvas = await db.get(AnalysisCanvas, latest_snap.source_canvas_id)
    if canvas is None:
        raise AppError(ErrorCode.VALIDATION_FAILED, "来源画布已删除，无法刷新该派生数据集")
    c_access = await canvas_access(ctx, db, canvas)
    if not c_access.can_view:
        raise AppError(ErrorCode.PERMISSION_DENIED, "无权访问来源画布，无法刷新派生数据集")
    if not c_access.can_run or not c_access.can_export:
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "当前分享权限未开放从来源画布刷新派生数据集",
            detail={"reason": "canvas_export_denied"},
        )
    if canvas.project_id is not None and not c_access.via_internal_share:
        c_proj = await evaluate_project_access(db, ctx=ctx, project_id=canvas.project_id)
        if not c_proj.can_read or not c_proj.can_run:
            raise AppError(ErrorCode.PERMISSION_DENIED, "当前项目角色无权执行来源画布")

    prev_params = (
        latest_snap.lineage_json.get("parameters", {})
        if isinstance(latest_snap.lineage_json, Mapping)
        and isinstance(latest_snap.lineage_json.get("parameters"), Mapping)
        else {}
    )
    effective_params = dict(payload.parameters) if payload.parameters is not None else dict(prev_params)
    refresh_mode = AnalysisDerivedRefreshMode(latest_snap.refresh_mode)
    expected_canvas_version = canvas.version
    source_canvas_id = canvas.id
    source_node_id = latest_snap.source_node_id
    source_port = latest_snap.source_port
    prev_snapshot_version = latest_snap.snapshot_version
    ds_project_id = dataset.project_id

    # 2. 隔离执行全量重算
    prepared = await _prepare_and_execute_derivation(
        ctx,
        db,
        platform,
        canvas=canvas,
        target_project_id=ds_project_id,
        node_id=source_node_id,
        port=source_port,
        parameter_values=effective_params,
        run_id=payload.run_id,
        box=box,
        settings=settings,
        clock=clock,
    )

    # 3. 切入写事务守卫：加行锁校验乐观锁与上游权限未漂移 -> 落盘 -> 追加新快照版本 -> 写审计
    ctx = (
        await enter_tenant_write_guard(ctx, platform, db, required_permission=ANALYSIS_DATASET_MANAGE, clock=clock)
    ).ctx
    require_permission(ctx, ANALYSIS_DATASET_READ)
    require_permission(ctx, ANALYSIS_CANVAS_READ)
    require_permission(ctx, ANALYSIS_CANVAS_EXECUTE)
    write_now = read_clock(clock)

    live_ds = await db.get(AnalysisDataset, dataset_id, with_for_update=True)
    if live_ds is None:
        raise AppError(ErrorCode.NOT_FOUND, "数据集不存在")
    if live_ds.project_id is not None:
        live_proj = await evaluate_project_access(db, ctx=ctx, project_id=live_ds.project_id)
        if not live_proj.can_read:
            raise AppError(ErrorCode.NOT_FOUND, "数据集不存在")
        if live_proj.archived or not live_proj.can_edit_assets:
            raise AppError(ErrorCode.PERMISSION_DENIED, "当前项目角色或归档状态不允许刷新派生数据集")
    elif live_ds.owner_employee_id != ctx.employee_id:
        live_binding = _parse_derived_binding(live_ds)
        live_cols = list(live_binding.columns) if live_binding is not None else []
        live_read = await evaluate_dataset_access(
            db,
            ctx=ctx,
            dataset=live_ds,
            target_project_id=None,
            required_operation="read",
            all_columns=live_cols,
        )
        if not live_read.allowed:
            raise AppError(ErrorCode.NOT_FOUND, "数据集不存在")
        live_edit = await evaluate_dataset_access(
            db,
            ctx=ctx,
            dataset=live_ds,
            target_project_id=None,
            required_operation="edit",
            all_columns=live_cols,
        )
        if not live_edit.allowed:
            raise AppError(ErrorCode.PERMISSION_DENIED, "无权刷新他人私有独立派生数据集")
    if live_ds.version != payload.expected_version:
        raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "数据集版本已变更，请刷新后重试")

    live_canvas = await db.get(AnalysisCanvas, source_canvas_id)
    live_access = await canvas_access(ctx, db, live_canvas) if live_canvas is not None else None
    if live_canvas is None or live_access is None or not live_access.can_view:
        raise AppError(ErrorCode.PERMISSION_DENIED, "来源画布已不可用，无法刷新派生数据集")
    if not live_access.can_run or not live_access.can_export:
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "来源画布运行或导出分享权限已变更，无法刷新派生数据集",
            detail={"reason": "canvas_export_denied"},
        )
    if live_canvas.version != expected_canvas_version:
        raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "来源画布在刷新期间已变更，请重试")

    await _recheck_live_sources_before_commit(ctx, db, prepared=prepared, live_canvas=live_canvas)

    next_snapshot_version = prev_snapshot_version + 1
    next_dataset_version = live_ds.version + 1
    snapshot_id = uuid4()
    lineage_json = _build_lineage_json(prepared, now=write_now)
    updated_binding = p2.DerivedBinding(
        columns=prepared.columns,
        field_metadata=prepared.field_metadata,
        snapshot_version=next_snapshot_version,
        source_canvas_id=prepared.canvas_id,
        source_canvas_version=prepared.canvas_version,
        source_node_id=prepared.node_id,
        source_port=prepared.port,
        total_rows=prepared.row_count,
        refresh_mode=refresh_mode,
        upstream_dataset_ids=prepared.dep_dataset_ids,
        rule_versions=prepared.rule_versions,
        plan_sha256=prepared.plan_sha256,
    )
    updated_definition = p2.DerivedDatasetDefinition(derived=updated_binding)

    final_path: Path | None = None
    stored_storage_key = ""
    commit_attempted = False
    try:
        stored_file, final_path = await files_service.store_generated(
            db,
            platform,
            tenant_id=ctx.tenant_id,
            category=FileCategory.BUSINESS_ATTACHMENT,
            owner_account_id=actor_account_id,
            owner_employee_id=ctx.employee_id,
            filename=f"derived_{dataset_id.hex[:8]}_v{next_snapshot_version}.parquet",
            mime_type="application/vnd.apache.parquet",
            data=prepared.parquet_bytes,
            storage_root=settings.file_storage_root,
            bound_object_type=DERIVED_BOUND_OBJECT_TYPE,
            bound_object_id=str(dataset_id),
            now=write_now,
        )
        stored_storage_key = stored_file.storage_key

        snapshot = AnalysisDerivedSnapshot(
            id=snapshot_id,
            dataset_id=dataset_id,
            snapshot_version=next_snapshot_version,
            source_canvas_id=prepared.canvas_id,
            source_canvas_version=prepared.canvas_version,
            source_node_id=prepared.node_id,
            source_port=prepared.port,
            stored_file_id=stored_file.id,
            source_sha256=prepared.source_sha256,
            row_count=prepared.row_count,
            column_schema=dict(prepared.columns),
            lineage_json=lineage_json,
            refresh_mode=refresh_mode.value,
            created_by_employee_id=ctx.employee_id,
            created_at=write_now,
        )
        db.add(snapshot)

        live_ds.definition = updated_definition.model_dump(mode="json")
        live_ds.version = next_dataset_version
        await db.flush()

        await write_tenant_audit(
            db,
            action=TenantAuditAction.ANALYSIS_DERIVED_DATASET_CREATE,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=actor_account_id,
            actor_employee_id=ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="analysis_dataset",
            target_id=dataset_id,
            detail={
                "dataset_id": str(dataset_id),
                "snapshot_version": next_snapshot_version,
                "canvas_id": str(prepared.canvas_id),
                "canvas_version": prepared.canvas_version,
                "node_id": prepared.node_id,
                "stored_file_id": str(stored_file.id),
                "row_count": prepared.row_count,
                "source_sha256": prepared.source_sha256,
            },
        )
        await enqueue_source_update_schedules_in_tx(
            db,
            tenant_id=ctx.tenant_id,
            dataset_id=dataset_id,
            source_version=next_snapshot_version,
            actor_account_id=actor_account_id,
            actor_employee_id=ctx.employee_id,
            clock=clock,
        )
        change_result = p2.DerivedDatasetChange(
            id=dataset_id,
            version=next_dataset_version,
            snapshot_id=snapshot_id,
            snapshot_version=next_snapshot_version,
            source_canvas_id=prepared.canvas_id,
            source_canvas_version=prepared.canvas_version,
            source_node_id=prepared.node_id,
            source_port=prepared.port,
            row_count=prepared.row_count,
            source_sha256=prepared.source_sha256,
            columns=prepared.columns,
            refresh_mode=refresh_mode,
        )
        if before_commit_in_tx is not None:
            await before_commit_in_tx(db, change_result)
        commit_attempted = True
        await db.commit()
    except BaseException:
        should_unlink = True
        if commit_attempted:
            # 提交已发出但结果不确定（含在途 COMMIT 尚未完成时客户端断线）：
            # 不可直接用未加锁查询判定回滚（可能早于原事务提交完成而误删物理文件）；
            # 必须先在新事务中对原事务持锁的既有 AnalysisDataset 行加 FOR UPDATE（短超时），
            # 等待原事务彻底结束（提交或回滚）后再以新语句快照查验 snapshot_id；
            # 仅在明确拿到行锁且快照确未落库时才清理，任何超时/不确定/异常均保守保留物理文件。
            should_unlink = False
            try:
                if db.in_transaction():
                    await db.rollback()
                await db.execute(sa.text("SET LOCAL lock_timeout = '5000ms'"))
                locked_ds_id = await db.scalar(
                    sa.select(AnalysisDataset.id)
                    .where(AnalysisDataset.id == dataset_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
                if locked_ds_id is not None:
                    persisted_snapshot_id = await db.scalar(
                        sa.select(AnalysisDerivedSnapshot.id)
                        .where(AnalysisDerivedSnapshot.id == snapshot_id)
                        .execution_options(populate_existing=True)
                    )
                    should_unlink = persisted_snapshot_id is None
                await db.rollback()
            except Exception as verify_exc:
                logger.warning(
                    "派生快照提交结果不确定，核实原事务终态失败，已保守保留物理快照文件待孤儿扫盘复查",
                    extra={
                        "dataset_id": str(dataset_id),
                        "snapshot_id": str(snapshot_id),
                        "storage_key": stored_storage_key,
                        "orphan_file_pending_sweep": True,
                        "error_type": type(verify_exc).__name__,
                    },
                )
                try:
                    if db.in_transaction():
                        await db.rollback()
                except Exception as rb_exc:
                    logger.warning(
                        "派生快照终态核实失败后回滚清理会话失败",
                        extra={"dataset_id": str(dataset_id), "error_type": type(rb_exc).__name__},
                    )
                should_unlink = False
        if should_unlink and final_path is not None:
            _cleanup_uncommitted_snapshot_file(
                final_path,
                dataset_id=dataset_id,
                snapshot_id=snapshot_id,
                storage_key=stored_storage_key,
            )
        raise

    return change_result


async def get_lineage_and_impact(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    dataset_id: UUID,
) -> p2.DatasetLineageAndImpact:
    """返回指定数据集的上游血缘（来源画布、输入版本、规则版本）与当前调用者可见的下游影响面。"""
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)
    if ctx.is_support_session or ctx.is_service_account:
        raise AppError(ErrorCode.PERMISSION_DENIED, "排障或服务会话不可查询数据集血缘影响面")
    require_permission(ctx, ANALYSIS_DATASET_READ)

    dataset = await db.get(AnalysisDataset, dataset_id)
    if dataset is None:
        raise AppError(ErrorCode.NOT_FOUND, "数据集不存在")

    if dataset.project_id is not None:
        ds_proj = await evaluate_project_access(db, ctx=ctx, project_id=dataset.project_id)
        if not ds_proj.can_read:
            raise AppError(ErrorCode.NOT_FOUND, "数据集不存在")

    all_cols = _all_columns_for_any_dataset(dataset)
    ds_access = await evaluate_dataset_access(
        db,
        ctx=ctx,
        dataset=dataset,
        target_project_id=dataset.project_id,
        required_operation="read",
        all_columns=all_cols,
    )
    can_view_dataset = ds_access.allowed
    if can_view_dataset and ds_access.uses_legacy_object_grants:
        obj_access = await check_object_access(
            db,
            ctx=ctx,
            object_type=DATASET_OBJECT,
            object_id=dataset.id,
            owner_employee_id=dataset.owner_employee_id,
            manage_permission=ANALYSIS_DATASET_MANAGE,
        )
        can_view_dataset = obj_access.can_read
    raw_kind = str((dataset.definition or {}).get("kind", "unknown"))
    if dataset.project_id is None and raw_kind in {"file", "derived"}:
        if not can_view_dataset and dataset.owner_employee_id != ctx.employee_id:
            raise AppError(ErrorCode.NOT_FOUND, "数据集不存在")
    elif not can_view_dataset and not has_permission(ctx, ANALYSIS_DATASET_MANAGE):
        raise AppError(ErrorCode.NOT_FOUND, "数据集不存在")

    accessible_projects = await list_accessible_project_ids(db, ctx=ctx)

    def _proj_visible(pid: UUID | None) -> bool:
        return pid is None or pid in accessible_projects

    derived_binding = _parse_derived_binding(dataset)
    is_derived = derived_binding is not None
    dataset_kind = "derived" if is_derived else str((dataset.definition or {}).get("kind", "unknown"))
    input_version: int | None = None
    if not is_derived:
        regular_def = dto.DatasetDefinition.model_validate(dataset.definition)
        input_version = regular_def.file.input_version if regular_def.file else None

    # 1. 上游血缘（针对派生数据集）
    snapshot_version: int | None = None
    source_canvas_id: UUID | None = None
    source_canvas_name: str | None = None
    source_canvas_version: int | None = None
    source_node_id: str | None = None
    source_port: str | None = None
    plan_sha256: str | None = None
    rule_versions: dict[str, list[int]] = {}
    upstream_sources: list[p2.LineageUpstreamSourceItem] = []

    if is_derived:
        latest_snap = await db.scalar(
            sa.select(AnalysisDerivedSnapshot)
            .where(AnalysisDerivedSnapshot.dataset_id == dataset.id)
            .order_by(AnalysisDerivedSnapshot.snapshot_version.desc())
            .limit(1)
        )
        if latest_snap is not None:
            snapshot_version = latest_snap.snapshot_version
            source_canvas_id = latest_snap.source_canvas_id
            source_canvas_version = latest_snap.source_canvas_version
            source_node_id = latest_snap.source_node_id
            source_port = latest_snap.source_port
            lineage = latest_snap.lineage_json if isinstance(latest_snap.lineage_json, Mapping) else {}
            raw_sha = lineage.get("plan_sha256")
            plan_sha256 = str(raw_sha) if isinstance(raw_sha, str) else None
            if "rule_versions" in lineage:
                rule_versions = parse_rule_versions_map(
                    lineage["rule_versions"], field_name="derived_snapshot.lineage_json.rule_versions"
                )
            if (
                source_canvas_id is not None
                and (src_canvas := await db.get(AnalysisCanvas, source_canvas_id)) is not None
                and _proj_visible(src_canvas.project_id)
                and (await canvas_access(ctx, db, src_canvas)).can_view
            ):
                source_canvas_name = src_canvas.name

            raw_sources_val = lineage.get("sources")
            raw_sources: list[Any] = raw_sources_val if isinstance(raw_sources_val, list) else []
            for item in raw_sources:
                if not isinstance(item, Mapping) or not item.get("dataset_id"):
                    continue
                try:
                    up_id = UUID(str(item["dataset_id"]))
                except ValueError:
                    continue
                up_row = await db.get(AnalysisDataset, up_id)
                still_exists = up_row is not None
                up_name = "已删除来源"
                if up_row is not None:
                    if not _proj_visible(up_row.project_id):
                        up_name = "无权查看来源"
                    else:
                        up_access = await evaluate_dataset_access(
                            db,
                            ctx=ctx,
                            dataset=up_row,
                            target_project_id=dataset.project_id,
                            required_operation="read",
                            all_columns=_all_columns_for_any_dataset(up_row),
                        )
                        up_name = up_row.name if up_access.allowed else "无权查看来源"
                raw_in_ver = item.get("input_version")
                upstream_sources.append(
                    p2.LineageUpstreamSourceItem(
                        dataset_id=up_id,
                        name=up_name,
                        kind=str(item.get("kind", "unknown")),
                        dataset_version=int(item.get("dataset_version", 1)),
                        input_version=int(raw_in_ver) if raw_in_ver is not None else None,
                        required_operations=[str(op) for op in (item.get("required_operations") or [])],
                        still_exists=still_exists,
                    )
                )

    # 2. 下游受影响的可见派生数据集（按最新快照血缘判断，绝不泄露无权查看的私有项目资产）
    all_snaps = (
        await db.scalars(
            sa.select(AnalysisDerivedSnapshot).order_by(
                AnalysisDerivedSnapshot.dataset_id.asc(),
                AnalysisDerivedSnapshot.snapshot_version.desc(),
            )
        )
    ).all()
    latest_snap_by_ds: dict[UUID, AnalysisDerivedSnapshot] = {}
    for snap in all_snaps:
        if snap.dataset_id not in latest_snap_by_ds:
            latest_snap_by_ds[snap.dataset_id] = snap

    target_ds_str = str(dataset.id)
    candidate_derived_ids: list[UUID] = []
    for ds_id_key, snap in latest_snap_by_ds.items():
        if ds_id_key == dataset.id:
            continue
        lineage = snap.lineage_json if isinstance(snap.lineage_json, Mapping) else {}
        up_ids = {str(x) for x in (lineage.get("dataset_ids") or [])}
        if target_ds_str in up_ids:
            candidate_derived_ids.append(ds_id_key)

    downstream_derived: list[p2.LineageDownstreamAssetRef] = []
    visible_downstream_ds_ids: set[UUID] = set()
    if candidate_derived_ids:
        derived_rows = (
            await db.scalars(
                sa.select(AnalysisDataset)
                .where(AnalysisDataset.id.in_(candidate_derived_ids))
                .order_by(AnalysisDataset.name.asc(), AnalysisDataset.id.asc())
            )
        ).all()
        for d_row in derived_rows:
            if not _proj_visible(d_row.project_id):
                continue
            d_cols = _all_columns_for_any_dataset(d_row)
            d_access = await evaluate_dataset_access(
                db,
                ctx=ctx,
                dataset=d_row,
                target_project_id=d_row.project_id,
                required_operation="read",
                all_columns=d_cols,
            )
            if not d_access.allowed:
                continue
            visible_downstream_ds_ids.add(d_row.id)
            downstream_derived.append(
                p2.LineageDownstreamAssetRef(
                    asset_type="derived_dataset",
                    asset_id=d_row.id,
                    name=d_row.name,
                    project_id=d_row.project_id,
                    direct=True,
                )
            )

    # 3. 下游受影响的可见画布（直接依赖当前数据集，或依赖可见下游派生数据集）
    tracked_ds_ids = {dataset.id} | visible_downstream_ds_ids
    direct_canvas_ids = set(
        (await db.scalars(sa.select(CanvasDataset.canvas_id).where(CanvasDataset.dataset_id == dataset.id))).all()
    )
    indirect_canvas_ids: set[UUID] = set()
    if visible_downstream_ds_ids:
        indirect_canvas_ids = set(
            (
                await db.scalars(
                    sa.select(CanvasDataset.canvas_id).where(CanvasDataset.dataset_id.in_(visible_downstream_ds_ids))
                )
            ).all()
        )
    candidate_canvas_ids = direct_canvas_ids | indirect_canvas_ids

    downstream_canvases: list[p2.LineageDownstreamAssetRef] = []
    visible_affected_canvas_ids: set[UUID] = set()
    if candidate_canvas_ids and has_permission(ctx, ANALYSIS_CANVAS_READ):
        canvas_rows = (
            await db.scalars(
                sa.select(AnalysisCanvas)
                .where(AnalysisCanvas.id.in_(candidate_canvas_ids))
                .order_by(AnalysisCanvas.updated_at.desc(), AnalysisCanvas.id.asc())
            )
        ).all()
        for cv in canvas_rows:
            if not _proj_visible(cv.project_id):
                continue
            if not (await canvas_access(ctx, db, cv)).can_view:
                continue
            dep_ids = extract_dataset_ids_from_definition(cv.definition) | cv.dataset_ids
            if not (dep_ids & tracked_ds_ids):
                continue
            if not await check_dependencies_authorized(ctx, db, dep_ids, project_id=cv.project_id):
                continue
            visible_affected_canvas_ids.add(cv.id)
            downstream_canvases.append(
                p2.LineageDownstreamAssetRef(
                    asset_type="canvas",
                    asset_id=cv.id,
                    name=cv.name,
                    project_id=cv.project_id,
                    direct=(cv.id in direct_canvas_ids),
                )
            )

    # 4. 下游受影响的可见仪表盘（严格复用仪表盘细粒度能力判定，独立私有仪表盘不因全局管理码泄露）
    downstream_dashboards: list[p2.LineageDownstreamAssetRef] = []
    if visible_affected_canvas_ids and has_permission(ctx, ANALYSIS_CANVAS_READ):
        from app.modules.analysis import dashboards_service

        dash_rows = list(
            (
                await db.scalars(
                    sa.select(AnalysisDashboard).order_by(
                        AnalysisDashboard.updated_at.desc(), AnalysisDashboard.id.asc()
                    )
                )
            ).all()
        )
        dash_caps = await dashboards_service.evaluate_dashboards_capabilities_batch(ctx, db, dash_rows)
        for dash in dash_rows:
            if not dash_caps[dash.id].can_view:
                continue
            ref_cids: set[UUID] = set()
            for raw_cid in dash.canvas_ids or []:
                try:
                    ref_cids.add(UUID(str(raw_cid)))
                except ValueError:
                    continue
            if ref_cids & visible_affected_canvas_ids:
                downstream_dashboards.append(
                    p2.LineageDownstreamAssetRef(
                        asset_type="dashboard",
                        asset_id=dash.id,
                        name=dash.name,
                        project_id=dash.project_id,
                        direct=False,
                    )
                )

    # 5. 下游受影响的可见分析报告（严格复用报告细粒度能力判定，独立私有报告不因全局管理码泄露）
    downstream_reports: list[p2.LineageDownstreamAssetRef] = []
    if visible_affected_canvas_ids and has_permission(ctx, ANALYSIS_CANVAS_READ):
        from app.modules.analysis import reports_service

        report_rows = list(
            (
                await db.scalars(
                    sa.select(AnalysisReport).order_by(AnalysisReport.updated_at.desc(), AnalysisReport.id.asc())
                )
            ).all()
        )
        report_caps = await reports_service.evaluate_reports_capabilities_batch(ctx, db, report_rows)
        for report in report_rows:
            if not report_caps[report.id].can_view:
                continue
            ref_cids = set()
            for raw_cid in report.canvas_ids or []:
                try:
                    ref_cids.add(UUID(str(raw_cid)))
                except ValueError:
                    continue
            if ref_cids & visible_affected_canvas_ids:
                downstream_reports.append(
                    p2.LineageDownstreamAssetRef(
                        asset_type="report",
                        asset_id=report.id,
                        name=report.title,
                        project_id=report.project_id,
                        direct=False,
                    )
                )

    total_downstream = (
        len(downstream_canvases) + len(downstream_derived) + len(downstream_dashboards) + len(downstream_reports)
    )
    return p2.DatasetLineageAndImpact(
        dataset_id=dataset.id,
        dataset_name=dataset.name,
        dataset_kind=dataset_kind,
        dataset_version=dataset.version,
        project_id=dataset.project_id,
        is_derived=is_derived,
        input_version=input_version,
        snapshot_version=snapshot_version,
        source_canvas_id=source_canvas_id,
        source_canvas_name=source_canvas_name,
        source_canvas_version=source_canvas_version,
        source_node_id=source_node_id,
        source_port=source_port,
        plan_sha256=plan_sha256,
        rule_versions=rule_versions,
        upstream_sources=upstream_sources,
        downstream_canvases=downstream_canvases,
        downstream_derived_datasets=downstream_derived,
        downstream_dashboards=downstream_dashboards,
        downstream_reports=downstream_reports,
        total_downstream_affected=total_downstream,
    )


__all__ = [
    "DERIVED_BOUND_OBJECT_TYPE",
    "create_derived_dataset",
    "get_lineage_and_impact",
    "load_derived_dataset_frame",
    "refresh_derived_dataset",
    "release_all_derived_dataset_snapshots",
]
