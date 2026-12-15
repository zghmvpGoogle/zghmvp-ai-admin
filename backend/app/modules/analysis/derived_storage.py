"""派生数据集快照读取与绑定文件释放（复核逻辑统一收敛于 scope_verify，无环依赖）。"""

from __future__ import annotations

import hashlib
import io
from datetime import datetime
from uuid import UUID

import polars as pl
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import TenantContext
from app.auth.analysis_access import evaluate_dataset_access, evaluate_project_access
from app.auth.permissions import ANALYSIS_DATASET_READ
from app.core.errors import AppError, ErrorCode
from app.core.settings import Settings
from app.db.tenant.analysis import AnalysisDataset, AnalysisDerivedSnapshot
from app.modules.analysis.dataset_meta import has_permission
from app.modules.analysis.scope_verify import (
    DERIVED_BOUND_OBJECT_TYPE as DERIVED_BOUND_OBJECT_TYPE,
)
from app.modules.analysis.scope_verify import (
    MAX_DERIVED_LINEAGE_DEPTH as MAX_DERIVED_LINEAGE_DEPTH,
)
from app.modules.analysis.scope_verify import (
    _evaluate_derived_upstream_access as _evaluate_derived_upstream_access,
)
from app.modules.analysis.scope_verify import (
    _parse_derived_binding as _parse_derived_binding,
)
from app.modules.analysis.scope_verify import (
    _verify_upstream_lineage_access as _verify_upstream_lineage_access,
)
from app.modules.files import service as files_service


async def load_derived_dataset_frame(
    ctx: TenantContext,
    db: AsyncSession,
    *,
    dataset: AnalysisDataset,
    settings: Settings,
    max_rows: int,
    structure_only: bool = False,
) -> pl.DataFrame:
    """读取派生数据集快照：先强制重验自身及全部上游血缘实时权限与撤权，通过后再读回 Parquet（Fail-Fast）。"""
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
        raise AppError(ErrorCode.INTERNAL_ERROR, "派生数据集缺少绑定版本的快照记录")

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
