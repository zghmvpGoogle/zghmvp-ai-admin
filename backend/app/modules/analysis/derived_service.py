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

import contextlib
import hashlib
import io
from collections.abc import Mapping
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
    EffectiveDatasetAccess,
    evaluate_dataset_access,
    evaluate_project_access,
    list_accessible_project_ids,
)
from app.auth.authorization import align_read_grants_to_snapshot
from app.auth.field_policy import FieldPolicyLevel, is_field_level_at_least
from app.auth.guard import UtcClock, enter_tenant_write_guard, read_clock
from app.auth.object_access import check_object_access
from app.auth.permissions import (
    ANALYSIS_CANVAS_EXECUTE,
    ANALYSIS_CANVAS_MANAGE,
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
from app.modules.analysis import export_service
from app.modules.analysis import phase2_assets_schemas as p2
from app.modules.analysis import schemas as dto
from app.modules.analysis.org_match_service import capture_org_match_scope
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
)
from app.modules.files import service as files_service

DERIVED_BOUND_OBJECT_TYPE = "analysis_derived_dataset"
MAX_DERIVED_LINEAGE_DEPTH = 8


def _parse_derived_binding(dataset: AnalysisDataset) -> p2.DerivedBinding | None:
    if not isinstance(dataset.definition, Mapping) or dataset.definition.get("kind") != "derived":
        return None
    raw_derived = dataset.definition.get("derived")
    if not isinstance(raw_derived, Mapping):
        return None
    try:
        return p2.DerivedBinding.model_validate(raw_derived)
    except ValueError:
        return None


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
    evaluated_sources: list[export_service._EvaluatedSource]
    evaluated_by_id: dict[UUID, export_service._EvaluatedSource]
    rule_versions: dict[str, int]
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
    evaluated_sources: list[export_service._EvaluatedSource] = []
    evaluated_by_id: dict[UUID, export_service._EvaluatedSource] = {}
    for ds_id in dep_dataset_ids:
        ds = await db.get(AnalysisDataset, ds_id)
        if ds is None:
            raise AppError(ErrorCode.PERMISSION_DENIED, "画布依赖的数据集不存在或不可用")
        evaluated, denied_reason = await export_service._evaluate_source_for_export(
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
        op_ok, op_reason = await export_service._verify_extra_operations_cover_scope(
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
            "input_version": src.definition.file.input_version if src.definition.file else None,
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
        rechecked, denied_reason = await export_service._evaluate_source_for_export(
            ctx,
            db,
            ds,
            project_id=live_canvas.project_id,
            require_export_operation=False,
        )
        if rechecked is None:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "依赖来源数据集运行权限已变更，请重试",
                detail={"dataset_id": str(ds_id), "reason": denied_reason or "run_denied"},
            )
        orig_src = prepared.evaluated_by_id[ds_id]
        if not export_service._is_row_scope_at_least(rechecked.row_scope_detail, orig_src.row_scope_detail):
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "依赖来源数据集行级范围或字段策略已收窄，请重试",
                detail={"dataset_id": str(ds_id), "reason": "run_scope_narrowed"},
            )
        op_ok, op_reason = await export_service._verify_extra_operations_cover_scope(
            ctx,
            db,
            ds,
            definition=rechecked.definition,
            project_id=live_canvas.project_id,
            extra_operations=prepared.extra_ops_by_source.get(ds_id, ()),
            baseline_scope_detail=orig_src.row_scope_detail,
            uses_legacy_object_grants=rechecked.policy_access.uses_legacy_object_grants,
        )
        if not op_ok:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "依赖来源数据集所需组合或代码授权已变更或收窄，请重试",
                detail={"dataset_id": str(ds_id), "reason": op_reason or "operation_revoked"},
            )
    if prepared.org_match_scope.get("has_org_match"):
        covers_org, _ = await export_service._org_match_scope_status(
            ctx, db, {"org_match_scope": prepared.org_match_scope}
        )
        if not covers_org:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "组织匹配可见范围已变更，请重试",
                detail={"reason": "org_match_scope_narrowed"},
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
    if not c_access.can_read:
        raise AppError(ErrorCode.NOT_FOUND, "画布不可用")
    if canvas.version != payload.canvas_version:
        raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "画布已变更，请刷新后重试")

    if canvas.project_id is not None:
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
    if live_canvas is None or not (await canvas_access(ctx, db, live_canvas)).can_read:
        raise AppError(ErrorCode.NOT_FOUND, "画布不可用")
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
        await db.commit()
    except BaseException:
        if final_path is not None:
            with contextlib.suppress(OSError):
                final_path.unlink()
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
    if not (await canvas_access(ctx, db, canvas)).can_read:
        raise AppError(ErrorCode.PERMISSION_DENIED, "无权访问来源画布，无法刷新派生数据集")
    if canvas.project_id is not None:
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
    if live_ds.version != payload.expected_version:
        raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "数据集版本已变更，请刷新后重试")

    live_canvas = await db.get(AnalysisCanvas, source_canvas_id)
    if live_canvas is None or not (await canvas_access(ctx, db, live_canvas)).can_read:
        raise AppError(ErrorCode.PERMISSION_DENIED, "来源画布已不可用，无法刷新派生数据集")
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
        await db.commit()
    except BaseException:
        if final_path is not None:
            with contextlib.suppress(OSError):
                final_path.unlink()
        raise

    return p2.DerivedDatasetChange(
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


async def _evaluate_derived_upstream_access(
    ctx: TenantContext,
    db: AsyncSession,
    dataset: AnalysisDataset,
    *,
    binding: p2.DerivedBinding,
    project_id: UUID | None,
) -> tuple[EffectiveDatasetAccess | None, dict[str, Any] | None, dict[str, FieldPolicyLevel], str | None]:
    all_cols = list(binding.columns)
    run_access = await evaluate_dataset_access(
        db,
        ctx=ctx,
        dataset=dataset,
        target_project_id=project_id,
        required_operation="run",
        all_columns=all_cols,
    )
    if not run_access.allowed or run_access.uses_legacy_object_grants:
        return None, None, {}, run_access.denied_reason or "upstream_run_denied"
    scope_detail = export_service._serialize_row_scope_detail(run_access, None)
    field_levels = {col: run_access.field_levels.get(col, FieldPolicyLevel.PLAIN) for col in all_cols}
    return run_access, scope_detail, field_levels, None


async def _verify_upstream_lineage_access(
    ctx: TenantContext,
    db: AsyncSession,
    *,
    dataset: AnalysisDataset,
    snapshot: AnalysisDerivedSnapshot,
    visited: set[UUID],
    depth: int = 0,
) -> None:
    """强制重验派生快照血缘中全部上游来源的实时 run、行/列范围、combine/code 与组织匹配权限（fail-closed）。"""
    if depth > MAX_DERIVED_LINEAGE_DEPTH:
        raise AppError(ErrorCode.PERMISSION_DENIED, "派生数据集血缘链超过最大复核深度，拒绝读取")

    lineage = snapshot.lineage_json if isinstance(snapshot.lineage_json, Mapping) else {}
    snap_sources = lineage.get("sources")
    recorded_ids_raw = lineage.get("dataset_ids")
    if not isinstance(snap_sources, list) or not snap_sources:
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "派生数据集缺少有效血缘依据，拒绝读取",
            detail={"reason": "missing_lineage_sources"},
        )

    recorded_id_set: set[str] = set()
    if isinstance(recorded_ids_raw, list):
        recorded_id_set = {str(x) for x in recorded_ids_raw if x is not None}

    upstream_project_id: UUID | None = dataset.project_id
    if "source_project_id" in lineage:
        raw_src_proj = lineage.get("source_project_id")
        if raw_src_proj is None:
            upstream_project_id = None
        else:
            try:
                upstream_project_id = UUID(str(raw_src_proj))
            except ValueError:
                raise AppError(ErrorCode.PERMISSION_DENIED, "派生数据集血缘项目上下文损坏，拒绝读取") from None
            if upstream_project_id != dataset.project_id:
                src_proj = await evaluate_project_access(db, ctx=ctx, project_id=upstream_project_id)
                if not src_proj.can_read:
                    raise AppError(
                        ErrorCode.PERMISSION_DENIED,
                        "无权访问派生数据集上游所属分析项目，拒绝读取",
                        detail={"reason": "upstream_project_revoked"},
                    )

    raw_req_ops_map = lineage.get("upstream_required_operations")
    req_ops_map: Mapping[str, Any] = raw_req_ops_map if isinstance(raw_req_ops_map, Mapping) else {}

    verified_ids: set[str] = set()
    for snap in snap_sources:
        if not isinstance(snap, Mapping) or not snap.get("dataset_id"):
            raise AppError(ErrorCode.PERMISSION_DENIED, "派生数据集上游血缘条目残缺，拒绝读取")
        try:
            up_ds_id = UUID(str(snap["dataset_id"]))
        except ValueError:
            raise AppError(ErrorCode.PERMISSION_DENIED, "派生数据集上游编号格式无效，拒绝读取") from None

        verified_ids.add(str(up_ds_id))
        if up_ds_id in visited:
            raise AppError(ErrorCode.PERMISSION_DENIED, "检测到派生数据集血缘循环，拒绝读取")

        up_ds = await db.get(AnalysisDataset, up_ds_id)
        if up_ds is None:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "上游血缘数据集已删除，拒绝读取派生数据集",
                detail={"dataset_id": str(up_ds_id), "reason": "upstream_deleted"},
            )
        if up_ds.project_id is not None:
            up_proj = await evaluate_project_access(db, ctx=ctx, project_id=up_ds.project_id)
            if not up_proj.can_read:
                raise AppError(
                    ErrorCode.PERMISSION_DENIED,
                    "上游血缘数据集所属项目权限已撤销，拒绝读取派生数据集",
                    detail={"dataset_id": str(up_ds_id), "reason": "upstream_project_revoked"},
                )

        snap_scope_detail = snap.get("row_scope_detail")
        if not isinstance(snap_scope_detail, Mapping) or not snap_scope_detail:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "上游血缘缺少行级范围基线，拒绝读取派生数据集",
                detail={"dataset_id": str(up_ds_id), "reason": "missing_row_scope_baseline"},
            )
        snap_field_levels = snap.get("field_levels")
        if not isinstance(snap_field_levels, Mapping):
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "上游血缘缺少字段策略基线，拒绝读取派生数据集",
                detail={"dataset_id": str(up_ds_id), "reason": "missing_field_policy_baseline"},
            )

        extra_ops_set: set[str] = set()
        for raw_op_list in (snap.get("required_operations"), req_ops_map.get(str(up_ds_id))):
            if isinstance(raw_op_list, list):
                for op in raw_op_list:
                    if str(op) in {"combine", "code"}:
                        extra_ops_set.add(str(op))
        extra_ops = tuple(sorted(extra_ops_set))

        up_derived_binding = _parse_derived_binding(up_ds)
        if up_derived_binding is not None:
            up_access, cur_scope_detail, cur_field_levels, denied_reason = await _evaluate_derived_upstream_access(
                ctx,
                db,
                up_ds,
                binding=up_derived_binding,
                project_id=upstream_project_id,
            )
            if up_access is None or cur_scope_detail is None:
                raise AppError(
                    ErrorCode.PERMISSION_DENIED,
                    "上游派生数据集权限已撤销，拒绝读取派生数据集",
                    detail={"dataset_id": str(up_ds_id), "reason": denied_reason or "upstream_run_denied"},
                )
            for col, raw_lvl in snap_field_levels.items():
                snap_lvl = FieldPolicyLevel(str(raw_lvl))
                if snap_lvl is FieldPolicyLevel.HIDE:
                    continue
                cur_lvl = cur_field_levels.get(str(col), FieldPolicyLevel.HIDE)
                if not is_field_level_at_least(cur_lvl, snap_lvl):
                    raise AppError(
                        ErrorCode.PERMISSION_DENIED,
                        "上游派生数据集字段策略已收窄，拒绝读取派生数据集",
                        detail={"dataset_id": str(up_ds_id), "reason": "upstream_field_policy_narrowed"},
                    )
            if not export_service._is_row_scope_at_least(cur_scope_detail, snap_scope_detail):
                raise AppError(
                    ErrorCode.PERMISSION_DENIED,
                    "上游派生数据集行级范围已收窄，拒绝读取派生数据集",
                    detail={"dataset_id": str(up_ds_id), "reason": "upstream_row_scope_narrowed"},
                )
            all_up_cols = list(up_derived_binding.columns)
            for op in extra_ops:
                op_access = await evaluate_dataset_access(
                    db,
                    ctx=ctx,
                    dataset=up_ds,
                    target_project_id=upstream_project_id,
                    required_operation=op,
                    all_columns=all_up_cols,
                )
                if not op_access.allowed:
                    raise AppError(
                        ErrorCode.PERMISSION_DENIED,
                        "上游派生数据集所需组合或代码权限已撤销，拒绝读取派生数据集",
                        detail={"dataset_id": str(up_ds_id), "reason": f"{op}_operation_revoked"},
                    )
                op_scope = export_service._serialize_row_scope_detail(op_access, None)
                if not export_service._is_row_scope_at_least(op_scope, snap_scope_detail):
                    raise AppError(
                        ErrorCode.PERMISSION_DENIED,
                        "上游派生数据集所需组合或代码范围已收窄，拒绝读取派生数据集",
                        detail={"dataset_id": str(up_ds_id), "reason": f"{op}_scope_narrowed"},
                    )
            # 递归校验嵌套派生数据集的更上游血缘
            up_snap = await db.scalar(
                sa.select(AnalysisDerivedSnapshot)
                .where(AnalysisDerivedSnapshot.dataset_id == up_ds.id)
                .order_by(AnalysisDerivedSnapshot.snapshot_version.desc())
                .limit(1)
            )
            if up_snap is None:
                raise AppError(ErrorCode.PERMISSION_DENIED, "上游派生数据集缺少快照血缘，拒绝读取")
            await _verify_upstream_lineage_access(
                ctx,
                db,
                dataset=up_ds,
                snapshot=up_snap,
                visited=visited | {up_ds.id},
                depth=depth + 1,
            )
        else:
            evaluated, denied_reason = await export_service._evaluate_source_for_export(
                ctx,
                db,
                up_ds,
                project_id=upstream_project_id,
                require_export_operation=False,
            )
            if evaluated is None:
                raise AppError(
                    ErrorCode.PERMISSION_DENIED,
                    "上游血缘数据集权限已撤销或不足，拒绝读取派生数据集",
                    detail={"dataset_id": str(up_ds_id), "reason": denied_reason or "upstream_run_denied"},
                )
            for col, raw_lvl in snap_field_levels.items():
                snap_lvl = FieldPolicyLevel(str(raw_lvl))
                if snap_lvl is FieldPolicyLevel.HIDE:
                    continue
                cur_lvl = evaluated.field_levels.get(str(col), FieldPolicyLevel.HIDE)
                if not is_field_level_at_least(cur_lvl, snap_lvl):
                    raise AppError(
                        ErrorCode.PERMISSION_DENIED,
                        "上游血缘数据集字段策略已收窄，拒绝读取派生数据集",
                        detail={"dataset_id": str(up_ds_id), "reason": "upstream_field_policy_narrowed"},
                    )
            if not export_service._is_row_scope_at_least(evaluated.row_scope_detail, snap_scope_detail):
                raise AppError(
                    ErrorCode.PERMISSION_DENIED,
                    "上游血缘数据集行级范围已收窄，拒绝读取派生数据集",
                    detail={"dataset_id": str(up_ds_id), "reason": "upstream_row_scope_narrowed"},
                )
            if extra_ops:
                op_ok, op_reason = await export_service._verify_extra_operations_cover_scope(
                    ctx,
                    db,
                    up_ds,
                    definition=evaluated.definition,
                    project_id=upstream_project_id,
                    extra_operations=extra_ops,
                    baseline_scope_detail=snap_scope_detail,
                    uses_legacy_object_grants=evaluated.policy_access.uses_legacy_object_grants,
                )
                if not op_ok:
                    raise AppError(
                        ErrorCode.PERMISSION_DENIED,
                        "上游血缘数据集所需组合或代码权限已撤销，拒绝读取派生数据集",
                        detail={"dataset_id": str(up_ds_id), "reason": op_reason or "upstream_operation_revoked"},
                    )

    if recorded_id_set and not recorded_id_set.issubset(verified_ids):
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "派生数据集血缘清单与来源详情不一致，拒绝读取",
            detail={"reason": "lineage_sources_mismatch"},
        )

    org_scope = lineage.get("org_match_scope")
    if isinstance(org_scope, Mapping) and org_scope.get("has_org_match"):
        covers_org, _ = await export_service._org_match_scope_status(ctx, db, lineage)
        if not covers_org:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "上游组织匹配可见范围已收窄，拒绝读取派生数据集",
                detail={"reason": "upstream_org_match_narrowed"},
            )


async def load_derived_dataset_frame(
    ctx: TenantContext,
    db: AsyncSession,
    *,
    dataset: AnalysisDataset,
    settings: Settings,
    max_rows: int,
    structure_only: bool = False,
) -> pl.DataFrame:
    """读取派生数据集快照：先强制重验自身及全部上游血缘实时权限与撤权，通过后再读回 Parquet。"""
    if ctx.is_support_session or ctx.is_service_account or not has_permission(ctx, ANALYSIS_DATASET_READ):
        raise AppError(ErrorCode.PERMISSION_DENIED, "无权读取该派生数据集")

    binding = _parse_derived_binding(dataset)
    if binding is None:
        raise AppError(ErrorCode.VALIDATION_FAILED, "数据集定义不是有效的派生数据集")

    if dataset.project_id is not None:
        proj = await evaluate_project_access(db, ctx=ctx, project_id=dataset.project_id)
        if not proj.can_read:
            raise AppError(ErrorCode.PERMISSION_DENIED, "无权访问所属项目的派生数据集")

    own_access = await evaluate_dataset_access(
        db,
        ctx=ctx,
        dataset=dataset,
        target_project_id=dataset.project_id,
        required_operation="read" if structure_only else "run",
        all_columns=list(binding.columns),
    )
    if not own_access.allowed or own_access.uses_legacy_object_grants:
        raise AppError(ErrorCode.PERMISSION_DENIED, "无权读取该派生数据集")

    snapshot = await db.scalar(
        sa.select(AnalysisDerivedSnapshot)
        .where(
            AnalysisDerivedSnapshot.dataset_id == dataset.id,
            AnalysisDerivedSnapshot.snapshot_version == binding.snapshot_version,
        )
        .limit(1)
    )
    if snapshot is None:
        snapshot = await db.scalar(
            sa.select(AnalysisDerivedSnapshot)
            .where(AnalysisDerivedSnapshot.dataset_id == dataset.id)
            .order_by(AnalysisDerivedSnapshot.snapshot_version.desc())
            .limit(1)
        )
    if snapshot is None:
        raise AppError(ErrorCode.INTERNAL_ERROR, "派生数据集缺少可用快照记录")

    # 强制重验全部上游血缘撤权，绝不让派生数据集成为权限绕过通道
    await _verify_upstream_lineage_access(
        ctx,
        db,
        dataset=dataset,
        snapshot=snapshot,
        visited={dataset.id},
    )

    if structure_only:
        schema = pl.Schema({k: pl.Float64 if v == "measure" else pl.String for k, v in binding.columns.items()})
        return pl.DataFrame(schema=schema)

    raw_parquet = await files_service.read_bound_file_bytes(
        db,
        tenant_id=ctx.tenant_id,
        file_id=snapshot.stored_file_id,
        object_type=DERIVED_BOUND_OBJECT_TYPE,
        object_id=str(dataset.id),
        storage_root=settings.file_storage_root,
    )
    if hashlib.sha256(raw_parquet).hexdigest() != snapshot.source_sha256:
        raise AppError(ErrorCode.INTERNAL_ERROR, "派生数据集快照完整性校验失败")

    try:
        frame = pl.read_parquet(io.BytesIO(raw_parquet))
    except pl.exceptions.PolarsError as exc:
        raise AppError(ErrorCode.INTERNAL_ERROR, "派生数据集快照格式损坏") from exc

    if frame.height > max_rows:
        raise AppError(ErrorCode.ANALYSIS_LIMIT, "派生数据集超过分析输入行数上限")

    canonical_cols = list(binding.columns)
    missing_cols = [col for col in canonical_cols if col not in frame.columns]
    if missing_cols:
        raise AppError(ErrorCode.INTERNAL_ERROR, "派生数据集快照列结构与定义不一致")
    return frame.select(canonical_cols)


async def release_all_derived_dataset_snapshots(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    dataset_id: UUID,
    now: datetime,
) -> int:
    """删除派生数据集时释放其全部快照绑定的租户存储文件，交由留存机制回收配额。"""
    return await files_service.release_bound_files(
        db,
        tenant_id=tenant_id,
        object_type=DERIVED_BOUND_OBJECT_TYPE,
        object_id=str(dataset_id),
        now=now,
    )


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
    if not can_view_dataset and not has_permission(ctx, ANALYSIS_DATASET_MANAGE):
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
    rule_versions: dict[str, int] = {}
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
            raw_rv = lineage.get("rule_versions")
            if isinstance(raw_rv, Mapping):
                rule_versions = {
                    str(k): int(v) for k, v in raw_rv.items() if isinstance(v, int) and not isinstance(v, bool)
                }
            if (
                source_canvas_id is not None
                and (src_canvas := await db.get(AnalysisCanvas, source_canvas_id)) is not None
                and _proj_visible(src_canvas.project_id)
                and (await canvas_access(ctx, db, src_canvas)).can_read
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
                up_name = str(item.get("name", ""))
                if up_row is not None:
                    up_name = "无权查看来源" if not _proj_visible(up_row.project_id) else up_row.name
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
            if not (await canvas_access(ctx, db, cv)).can_read:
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

    # 4. 下游受影响的可见仪表盘（仅传播可见画布，且仪表盘本身须属于可见项目或本人/管理权可见）
    downstream_dashboards: list[p2.LineageDownstreamAssetRef] = []
    if visible_affected_canvas_ids and has_permission(ctx, ANALYSIS_CANVAS_READ):
        dash_rows = (
            await db.scalars(
                sa.select(AnalysisDashboard).order_by(AnalysisDashboard.updated_at.desc(), AnalysisDashboard.id.asc())
            )
        ).all()
        for dash in dash_rows:
            if not _proj_visible(dash.project_id):
                continue
            if (
                dash.project_id is None
                and dash.owner_employee_id != ctx.employee_id
                and not has_permission(ctx, ANALYSIS_CANVAS_MANAGE)
            ):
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

    # 5. 下游受影响的可见分析报告
    downstream_reports: list[p2.LineageDownstreamAssetRef] = []
    if visible_affected_canvas_ids and has_permission(ctx, ANALYSIS_CANVAS_READ):
        report_rows = (
            await db.scalars(
                sa.select(AnalysisReport).order_by(AnalysisReport.updated_at.desc(), AnalysisReport.id.asc())
            )
        ).all()
        for report in report_rows:
            if not _proj_visible(report.project_id):
                continue
            if (
                report.project_id is None
                and report.owner_employee_id != ctx.employee_id
                and not has_permission(ctx, ANALYSIS_CANVAS_MANAGE)
            ):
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
