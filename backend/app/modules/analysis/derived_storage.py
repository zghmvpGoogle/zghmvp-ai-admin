"""派生数据集快照读取、上游血缘实时撤权复核与文件释放（供 validation 与 derived_service 共享，无环依赖）。"""

from __future__ import annotations

import hashlib
import io
from collections.abc import Mapping
from datetime import datetime
from typing import Any
from uuid import UUID

import polars as pl
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import TenantContext
from app.auth.analysis_access import (
    EffectiveDatasetAccess,
    evaluate_dataset_access,
    evaluate_project_access,
)
from app.auth.field_policy import FieldPolicyLevel, is_field_level_at_least
from app.auth.permissions import ANALYSIS_DATASET_READ
from app.core.errors import AppError, ErrorCode
from app.core.settings import Settings
from app.db.tenant.analysis import AnalysisDataset, AnalysisDerivedSnapshot
from app.modules.analysis import schemas as dto
from app.modules.analysis.dataset_meta import has_permission
from app.modules.analysis.scope_verify import (
    _evaluate_source_for_export,
    _is_row_scope_at_least,
    _org_match_scope_status,
    _serialize_row_scope_detail,
    _verify_extra_operations_cover_scope,
)
from app.modules.files import service as files_service

DERIVED_BOUND_OBJECT_TYPE = "analysis_derived_dataset"
MAX_DERIVED_LINEAGE_DEPTH = 8


def _parse_derived_binding(dataset: AnalysisDataset) -> dto.DerivedBinding | None:
    if not isinstance(dataset.definition, Mapping) or dataset.definition.get("kind") != "derived":
        return None
    raw_derived = dataset.definition.get("derived")
    if not isinstance(raw_derived, Mapping):
        return None
    try:
        return dto.DerivedBinding.model_validate(raw_derived)
    except ValueError:
        return None


async def _evaluate_derived_upstream_access(
    ctx: TenantContext,
    db: AsyncSession,
    dataset: AnalysisDataset,
    *,
    binding: dto.DerivedBinding,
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
    scope_detail = _serialize_row_scope_detail(run_access, None)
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
            if not _is_row_scope_at_least(cur_scope_detail, snap_scope_detail):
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
                op_scope = _serialize_row_scope_detail(op_access, None)
                if not _is_row_scope_at_least(op_scope, snap_scope_detail):
                    raise AppError(
                        ErrorCode.PERMISSION_DENIED,
                        "上游派生数据集所需组合或代码范围已收窄，拒绝读取派生数据集",
                        detail={"dataset_id": str(up_ds_id), "reason": f"{op}_scope_narrowed"},
                    )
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
            evaluated, denied_reason = await _evaluate_source_for_export(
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
            if not _is_row_scope_at_least(evaluated.row_scope_detail, snap_scope_detail):
                raise AppError(
                    ErrorCode.PERMISSION_DENIED,
                    "上游血缘数据集行级范围已收窄，拒绝读取派生数据集",
                    detail={"dataset_id": str(up_ds_id), "reason": "upstream_row_scope_narrowed"},
                )
            if extra_ops:
                op_ok, op_reason = await _verify_extra_operations_cover_scope(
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
        covers_org, _ = await _org_match_scope_status(ctx, db, lineage)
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
