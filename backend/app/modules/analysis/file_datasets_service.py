"""显式持久化文件数据集与批次版本管理服务（P1-05 / #312，ADR 0024 第四节）。

严格区分临时零落盘输入（ADR 0022，经 excel/inspect）与显式保存的持久化文件数据集：
- 仅本服务经 files 模块将无网隔离解析后的干净数据表以 Parquet 写入租户文件存储；
- 全程受租户存储配额行锁计量、SHA-256 完整性校验与留存清理管理；
- 不注册为 AI 工具：文件落盘、批次追加与删除属于高风险写操作，仅供显式人工交互调用。
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import io
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import Any, Literal
from uuid import UUID, uuid4

import polars as pl
import sqlalchemy as sa
from pydantic import JsonValue
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import TenantAuditAction, TenantContext, write_tenant_audit
from app.auth.analysis_access import (
    evaluate_dataset_access,
    evaluate_project_access,
    parse_business_key_group,
)
from app.auth.authorization import align_read_grants_to_snapshot
from app.auth.guard import UtcClock, enter_tenant_write_guard, read_clock
from app.auth.permissions import (
    ANALYSIS_DATASET_MANAGE,
    ANALYSIS_DATASET_READ,
)
from app.auth.tenant_audit import TenantAuditActorType, TenantAuditOutcome
from app.core.errors import AppError, ErrorCode
from app.core.settings import Settings
from app.db.tenant.analysis import (
    AnalysisDataset,
    AnalysisDatasetPolicy,
    AnalysisFileBatch,
    AnalysisFileBatchStatus,
    AnalysisProject,
    DatasetModelAccessLevel,
    DatasetPolicyEffect,
    DatasetRowScopeMode,
    DatasetScopeMigrationStatus,
)
from app.db.tenant.departments import Department
from app.db.tenant.employees import Employee, EmployeeType
from app.db.tenant.files import FileCategory
from app.db.tenant.object_grants import ObjectGrantGranteeType
from app.modules.analysis import excel
from app.modules.analysis import schemas as dto
from app.modules.analysis.schedule_triggers import enqueue_source_update_schedules_in_tx
from app.modules.files import service as files_service


def _has_perm(ctx: TenantContext, perm: str) -> bool:
    return not ctx.is_support_session and ctx.grants.has_permission_anywhere(perm)


def _require_perm(ctx: TenantContext, perm: str) -> None:
    if not _has_perm(ctx, perm):
        raise AppError(ErrorCode.PERMISSION_DENIED, "缺少分析数据集操作权限")


def _resolve_persisted_format(
    requested: Literal["auto", "xlsx", "csv", "tsv"],
    detected: Literal["xlsx", "csv"],
    filename: str,
) -> Literal["xlsx", "csv", "tsv"]:
    if detected == "xlsx":
        return "xlsx"
    if requested == "tsv" or filename.lower().endswith(".tsv"):
        return "tsv"
    return "csv"


async def _parse_uploaded_file_for_persistence(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    payload: dto.FileDatasetUploadBase,
    limits: excel.Limits,
    disconnected: Callable[[], Awaitable[bool]],
) -> tuple[pl.DataFrame, str, Literal["xlsx", "csv", "tsv"]]:
    """在无网隔离解析子进程完成安全校验与列归一化，返回干净 DataFrame、源文件 SHA-256 与格式。"""
    try:
        raw_bytes = base64.b64decode(payload.xlsx, validate=True)
    except ValueError:
        raise AppError(ErrorCode.VALIDATION_FAILED, "上传文件编码无效，请重新选择文件") from None
    source_sha256 = hashlib.sha256(raw_bytes).hexdigest()

    parser_fmt: Literal["auto", "xlsx", "csv"] = "csv" if payload.file_format == "tsv" else payload.file_format
    selected = [
        dto.ExcelSelectedColumn(index=col.index, name=col.name, kind=col.kind) for col in payload.selected_columns
    ]
    inspection = dto.ExcelInspection(
        run_id=uuid4(),
        node_id="file_batch",
        xlsx=payload.xlsx,
        sheet=payload.sheet,
        header=payload.header,
        header_end=payload.header_end,
        header_separator=payload.header_separator,
        data_start=payload.data_start,
        skip_tail_rows=payload.skip_tail_rows,
        fill_merged_cells=payload.fill_merged_cells,
        ignore_hidden=payload.ignore_hidden,
        formula_errors_as_null=payload.formula_errors_as_null,
        file_format=parser_fmt,
        selected_columns=selected,
    )
    await db.rollback()
    layout, frame = await excel.inspect(ctx, db, platform, limits, inspection, disconnected)
    clean_frame, _ = excel.normalize_selected_columns(layout, frame, selected)
    persisted_fmt = _resolve_persisted_format(payload.file_format, layout.detected_format, payload.original_filename)
    return clean_frame, source_sha256, persisted_fmt


async def _validate_file_policies(
    db: AsyncSession,
    policies: list[dto.DatasetPolicyInput],
    known_columns: set[str],
) -> None:
    seen_keys: set[tuple[UUID | None, ObjectGrantGranteeType, UUID, DatasetPolicyEffect]] = set()
    ref_projects: set[UUID] = set()
    emp_ids: set[UUID] = set()
    dept_ids: set[UUID] = set()
    for pol in policies:
        key = (pol.project_id, pol.grantee_type, pol.grantee_id, pol.effect)
        if key in seen_keys:
            raise AppError(ErrorCode.VALIDATION_FAILED, "存在重复的数据集策略条目")
        seen_keys.add(key)
        if pol.project_id is not None:
            ref_projects.add(pol.project_id)
        if pol.grantee_type is ObjectGrantGranteeType.EMPLOYEE:
            emp_ids.add(pol.grantee_id)
        else:
            dept_ids.add(pol.grantee_id)
        if pol.row_scope_mode is DatasetRowScopeMode.DEPARTMENT_DOMAIN:
            raise AppError(ErrorCode.VALIDATION_FAILED, "文件数据集无内部部门列，请使用整表或业务键限行策略")
        raw_cfg = pol.row_scope_config.model_dump(mode="json", exclude_none=True)
        if pol.row_scope_mode is DatasetRowScopeMode.BUSINESS_KEY:
            grp = parse_business_key_group(raw_cfg)
            if grp is None:
                raise AppError(ErrorCode.VALIDATION_FAILED, "业务键限行配置无效")
            if any(flt.column not in known_columns for flt in grp.filters):
                raise AppError(ErrorCode.VALIDATION_FAILED, "业务键限行引用了数据集未声明的列")
        if pol.field_policies and not set(pol.field_policies).issubset(known_columns):
            raise AppError(ErrorCode.VALIDATION_FAILED, "字段策略引用了数据集未声明的列")

    if ref_projects:
        found = set((await db.scalars(sa.select(AnalysisProject.id).where(AnalysisProject.id.in_(ref_projects)))).all())
        if found != ref_projects:
            raise AppError(ErrorCode.VALIDATION_FAILED, "策略引用的分析项目不存在")
    if emp_ids:
        found_e = set(
            (
                await db.scalars(
                    sa.select(Employee.id).where(
                        Employee.id.in_(emp_ids),
                        Employee.employee_type == EmployeeType.MEMBER.value,
                    )
                )
            ).all()
        )
        if found_e != emp_ids:
            raise AppError(ErrorCode.VALIDATION_FAILED, "被授权员工不存在或非有效成员")
    if dept_ids:
        found_d = set((await db.scalars(sa.select(Department.id).where(Department.id.in_(dept_ids)))).all())
        if found_d != dept_ids:
            raise AppError(ErrorCode.VALIDATION_FAILED, "被授权部门不存在")


def _build_field_metadata(selected: list[dto.FileColumnSelection]) -> dict[str, dto.FieldMeta]:
    meta: dict[str, dto.FieldMeta] = {}
    seen_ids: set[str] = set()
    for col in selected:
        fid = col.field_id or col.name
        if fid in seen_ids:
            raise AppError(ErrorCode.VALIDATION_FAILED, "稳定字段标识不能重复")
        seen_ids.add(fid)
        meta[col.name] = dto.FieldMeta(field_id=fid, label=(col.label or col.name).strip(), role=col.kind)
    return meta


async def create_file_dataset(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    payload: dto.FileDatasetCreate,
    settings: Settings,
    limits: excel.Limits,
    clock: UtcClock,
    disconnected: Callable[[], Awaitable[bool]],
) -> dto.FileDatasetChange:
    """用户显式选择「保存为可复用文件数据集」：隔离解析后落盘至租户存储并建立首批次与版本 1。"""
    ctx.require_human_account_id("持久化文件数据集仅供员工创建")
    _require_perm(ctx, ANALYSIS_DATASET_MANAGE)
    _require_perm(ctx, ANALYSIS_DATASET_READ)

    clean_frame, source_sha256, persisted_fmt = await _parse_uploaded_file_for_persistence(
        ctx, db, platform, payload, limits, disconnected
    )
    parquet_buf = io.BytesIO()
    clean_frame.write_parquet(parquet_buf)
    parquet_bytes = parquet_buf.getvalue()
    columns: dict[str, dto.Classification] = {col.name: col.kind for col in payload.selected_columns}
    field_meta = _build_field_metadata(payload.selected_columns)
    clean_orig_name, _ = files_service.sanitize_attachment_filename(payload.original_filename)

    # 切入写事务守卫并串行落盘、计量配额与写库
    ctx = (
        await enter_tenant_write_guard(ctx, platform, db, required_permission=ANALYSIS_DATASET_MANAGE, clock=clock)
    ).ctx
    _require_perm(ctx, ANALYSIS_DATASET_READ)
    now = read_clock(clock)

    if payload.project_id is not None:
        proj = await evaluate_project_access(db, ctx=ctx, project_id=payload.project_id)
        if not proj.can_read:
            raise AppError(ErrorCode.NOT_FOUND, "目标分析项目不存在或无权访问")
        if not proj.can_edit_assets:
            raise AppError(ErrorCode.PERMISSION_DENIED, "无权在目标项目中创建文件数据集")

    if payload.policies:
        await _validate_file_policies(db, payload.policies, set(columns))
        for ref_pid in {p.project_id for p in payload.policies if p.project_id is not None}:
            ref_proj = await evaluate_project_access(db, ctx=ctx, project_id=ref_pid)
            if not ref_proj.can_read:
                raise AppError(ErrorCode.NOT_FOUND, "策略引用的分析项目不存在或无权访问")
            if not ref_proj.can_edit_assets:
                raise AppError(ErrorCode.PERMISSION_DENIED, "无权为目标分析项目配置数据集策略")

    dataset_id = uuid4()
    batch_id = uuid4()
    file_binding = dto.FileBinding(
        columns=columns,
        field_metadata=field_meta,
        input_version=1,
        batch_count=1,
        total_rows=clean_frame.height,
    )
    definition = dto.DatasetDefinition(kind="file", file=file_binding)

    final_path: Path | None = None
    try:
        stored_file, final_path = await files_service.store_generated(
            db,
            platform,
            tenant_id=ctx.tenant_id,
            category=FileCategory.BUSINESS_ATTACHMENT,
            owner_account_id=ctx.require_human_account_id(),
            owner_employee_id=ctx.employee_id,
            filename=f"dataset_{dataset_id.hex[:8]}_b1.parquet",
            mime_type="application/vnd.apache.parquet",
            data=parquet_bytes,
            storage_root=settings.file_storage_root,
            bound_object_type="analysis_file_batch",
            bound_object_id=str(batch_id),
            now=now,
        )

        dataset = AnalysisDataset(
            id=dataset_id,
            name=payload.name.strip(),
            owner_employee_id=ctx.employee_id,
            source_id=None,
            project_id=payload.project_id,
            scope_migration_status=DatasetScopeMigrationStatus.MIGRATED_EQUIVALENT.value,
            definition=definition.model_dump(mode="json"),
            version=1,
        )
        db.add(dataset)
        await db.flush()

        batch = AnalysisFileBatch(
            id=batch_id,
            dataset_id=dataset_id,
            batch_no=1,
            batch_label=payload.batch_label.strip(),
            input_version=1,
            status=AnalysisFileBatchStatus.ACTIVE.value,
            original_filename=clean_orig_name,
            file_format=persisted_fmt,
            source_sha256=source_sha256,
            stored_file_id=stored_file.id,
            row_count=clean_frame.height,
            column_schema=dict(columns),
            uploaded_by_employee_id=ctx.employee_id,
            created_at=now,
        )
        db.add(batch)

        if payload.policies:
            for pol in payload.policies:
                db.add(
                    AnalysisDatasetPolicy(
                        id=uuid4(),
                        dataset_id=dataset_id,
                        project_id=pol.project_id,
                        grantee_type=pol.grantee_type.value,
                        grantee_id=pol.grantee_id,
                        include_descendants=(
                            pol.include_descendants if pol.grantee_type is ObjectGrantGranteeType.DEPARTMENT else False
                        ),
                        effect=pol.effect.value,
                        row_scope_mode=pol.row_scope_mode.value,
                        row_scope_config=pol.row_scope_config.model_dump(mode="json", exclude_none=True),
                        field_policies={col: lvl.value for col, lvl in pol.field_policies.items()},
                        allowed_operations=list(dict.fromkeys(pol.allowed_operations)),
                        model_access_level=pol.model_access_level.value,
                        granted_by_employee_id=ctx.employee_id,
                        granted_at=now,
                    )
                )
        else:
            # 未显式指定策略时仅授予创建者本人在当前项目/独立上下文内访问，绝不默认全租户可读。
            db.add(
                AnalysisDatasetPolicy(
                    id=uuid4(),
                    dataset_id=dataset_id,
                    project_id=payload.project_id,
                    grantee_type=ObjectGrantGranteeType.EMPLOYEE.value,
                    grantee_id=ctx.employee_id,
                    include_descendants=False,
                    effect=DatasetPolicyEffect.ALLOW.value,
                    row_scope_mode=DatasetRowScopeMode.ALL_ROWS.value,
                    row_scope_config={},
                    field_policies={},
                    allowed_operations=["read", "run", "edit", "export"],
                    model_access_level=DatasetModelAccessLevel.SUMMARY.value,
                    granted_by_employee_id=ctx.employee_id,
                    granted_at=now,
                )
            )

        await db.flush()
        await write_tenant_audit(
            db,
            action=TenantAuditAction.ANALYSIS_FILE_DATASET_CREATE,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=ctx.require_human_account_id(),
            actor_employee_id=ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="analysis_dataset",
            target_id=dataset_id,
            detail={
                "batch_no": 1,
                "input_version": 1,
                "row_count": clean_frame.height,
                "file_format": persisted_fmt,
                "source_sha256": source_sha256,
                "stored_file_id": str(stored_file.id),
            },
        )
        await db.commit()
    except BaseException:
        if final_path is not None:
            with contextlib.suppress(OSError):
                final_path.unlink()
        raise

    return dto.FileDatasetChange(
        id=dataset_id,
        version=1,
        input_version=1,
        batch_id=batch_id,
        batch_no=1,
        row_count=clean_frame.height,
        total_rows=clean_frame.height,
    )


async def list_dataset_batches(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    dataset_id: UUID,
    *,
    project_id: UUID | None = None,
) -> dto.FileBatchList:
    """查看持久化文件数据集的批次清单与当前输入版本。"""
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)
    _require_perm(ctx, ANALYSIS_DATASET_READ)

    dataset = await db.get(AnalysisDataset, dataset_id)
    if dataset is None:
        raise AppError(ErrorCode.NOT_FOUND, "数据集不存在")
    definition = dto.DatasetDefinition.model_validate(dataset.definition)
    if definition.file is None:
        raise AppError(ErrorCode.VALIDATION_FAILED, "仅持久化文件数据集支持批次查看")

    if dataset.project_id is not None:
        owner_proj = await evaluate_project_access(db, ctx=ctx, project_id=dataset.project_id)
        if not owner_proj.can_read:
            raise AppError(ErrorCode.NOT_FOUND, "数据集不存在")
    target_proj = project_id if project_id is not None else dataset.project_id
    if target_proj is not None and target_proj != dataset.project_id:
        proj = await evaluate_project_access(db, ctx=ctx, project_id=target_proj)
        if not proj.can_read:
            raise AppError(ErrorCode.NOT_FOUND, "数据集不存在")
    access = await evaluate_dataset_access(
        db,
        ctx=ctx,
        dataset=dataset,
        target_project_id=target_proj,
        required_operation="read",
        all_columns=list(definition.file.columns),
    )
    if dataset.project_id is None:
        # BL-056：独立私有文件数据集仅所有者或显式获授 read 策略者可查看批次清单，普通全局管理码不得绕过。
        if not access.allowed and dataset.owner_employee_id != ctx.employee_id:
            raise AppError(ErrorCode.NOT_FOUND, "数据集不存在")
    elif not access.allowed and not _has_perm(ctx, ANALYSIS_DATASET_MANAGE):
        raise AppError(ErrorCode.NOT_FOUND, "数据集不存在")

    batches = (
        await db.scalars(
            sa.select(AnalysisFileBatch)
            .where(AnalysisFileBatch.dataset_id == dataset_id)
            .order_by(AnalysisFileBatch.batch_no.asc())
        )
    ).all()
    size_by_file_id = await files_service.get_file_sizes_by_ids(db, [b.stored_file_id for b in batches])

    def _fmt(raw: str) -> Literal["xlsx", "csv", "tsv"]:
        if raw == "xlsx":
            return "xlsx"
        if raw == "tsv":
            return "tsv"
        return "csv"

    items = [
        dto.FileBatchItem(
            id=batch.id,
            batch_no=batch.batch_no,
            batch_label=batch.batch_label,
            input_version=batch.input_version,
            status=AnalysisFileBatchStatus(batch.status),
            original_filename=batch.original_filename,
            file_format=_fmt(batch.file_format),
            row_count=batch.row_count,
            size_bytes=size_by_file_id.get(batch.stored_file_id, 0),
            source_sha256=batch.source_sha256,
            created_at=batch.created_at,
        )
        for batch in batches
    ]
    return dto.FileBatchList(
        dataset_id=dataset.id,
        dataset_version=dataset.version,
        input_version=definition.file.input_version,
        total_rows=definition.file.total_rows,
        items=items,
    )


async def append_dataset_batch(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    dataset_id: UUID,
    payload: dto.FileBatchAppend,
    settings: Settings,
    limits: excel.Limits,
    clock: UtcClock,
    disconnected: Callable[[], Awaitable[bool]],
) -> dto.FileBatchChange:
    """向持久化文件数据集追加新批次：强制校验乐观锁、结构一致（列顺序无关）与重复批次冲突，成功后递增输入版本。"""
    ctx.require_human_account_id("追加文件批次仅供员工操作")
    _require_perm(ctx, ANALYSIS_DATASET_MANAGE)
    _require_perm(ctx, ANALYSIS_DATASET_READ)

    clean_frame, source_sha256, persisted_fmt = await _parse_uploaded_file_for_persistence(
        ctx, db, platform, payload, limits, disconnected
    )
    incoming_cols: dict[str, dto.Classification] = {col.name: col.kind for col in payload.selected_columns}
    clean_orig_name, _ = files_service.sanitize_attachment_filename(payload.original_filename)

    ctx = (
        await enter_tenant_write_guard(ctx, platform, db, required_permission=ANALYSIS_DATASET_MANAGE, clock=clock)
    ).ctx
    _require_perm(ctx, ANALYSIS_DATASET_READ)
    now = read_clock(clock)

    dataset = await db.get(AnalysisDataset, dataset_id, with_for_update=True)
    if dataset is None:
        raise AppError(ErrorCode.NOT_FOUND, "数据集不存在")
    definition = dto.DatasetDefinition.model_validate(dataset.definition)
    if definition.file is None:
        raise AppError(ErrorCode.VALIDATION_FAILED, "仅持久化文件数据集支持追加批次")
    if dataset.project_id is not None:
        proj = await evaluate_project_access(db, ctx=ctx, project_id=dataset.project_id)
        if not proj.can_read:
            raise AppError(ErrorCode.NOT_FOUND, "数据集不存在")
        if not proj.can_edit_assets:
            raise AppError(ErrorCode.PERMISSION_DENIED, "无权向该项目下的文件数据集追加批次")
    elif dataset.owner_employee_id != ctx.employee_id:
        # BL-056：非所有者不得仅凭 ANALYSIS_DATASET_MANAGE 直接追加他人私有独立文件数据集批次。
        file_cols = list(definition.file.columns)
        read_access = await evaluate_dataset_access(
            db,
            ctx=ctx,
            dataset=dataset,
            target_project_id=None,
            required_operation="read",
            all_columns=file_cols,
        )
        if not read_access.allowed:
            raise AppError(ErrorCode.NOT_FOUND, "数据集不存在")
        edit_access = await evaluate_dataset_access(
            db,
            ctx=ctx,
            dataset=dataset,
            target_project_id=None,
            required_operation="edit",
            all_columns=file_cols,
        )
        if not edit_access.allowed:
            raise AppError(ErrorCode.PERMISSION_DENIED, "无权向他人私有独立文件数据集追加批次")
    if dataset.version != payload.expected_version:
        raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "数据集版本已变更，请刷新后重试")

    # 1. 结构冲突检测（支持列顺序颠倒，但列名与角色必须完全一致）
    declared_cols = dict(definition.file.columns)
    missing = sorted(set(declared_cols) - set(incoming_cols))
    extra = sorted(set(incoming_cols) - set(declared_cols))
    type_mismatches = sorted(
        col for col in (set(declared_cols) & set(incoming_cols)) if declared_cols[col] != incoming_cols[col]
    )
    if missing or extra or type_mismatches:
        conflict_detail: dict[str, JsonValue] = {
            "conflict_kind": "schema_mismatch",
            "missing_columns": list(missing),
            "extra_columns": list(extra),
            "type_mismatches": list(type_mismatches),
        }
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "追加批次列结构与数据集定义不一致，请核对列名及维度/度量分类",
            detail=conflict_detail,
        )

    existing_batches = (
        await db.scalars(
            sa.select(AnalysisFileBatch)
            .where(AnalysisFileBatch.dataset_id == dataset_id)
            .order_by(AnalysisFileBatch.batch_no.asc())
        )
    ).all()
    active_batches = [b for b in existing_batches if b.status == AnalysisFileBatchStatus.ACTIVE.value]
    next_batch_no = (max((b.batch_no for b in existing_batches), default=0)) + 1

    # 2. 重复批次标签与重复内容（SHA-256）冲突提示（BL-044：未指定标签时按现有最大批次数自动递增）
    if payload.batch_label is not None:
        clean_label = payload.batch_label.strip()
    else:
        active_labels = {b.batch_label for b in active_batches}
        label_seq = next_batch_no
        while f"批次 {label_seq}" in active_labels:
            label_seq += 1
        clean_label = f"批次 {label_seq}"
    for active in active_batches:
        if active.batch_label == clean_label:
            raise AppError(
                ErrorCode.OBJECT_VERSION_CONFLICT,
                f"已存在同名活跃批次「{clean_label}」（第 {active.batch_no} 批），请修改批次标签后重试",
                detail={
                    "conflict_kind": "duplicate_batch_label",
                    "existing_batch_no": active.batch_no,
                    "existing_batch_label": active.batch_label,
                },
            )
        if not payload.allow_duplicate_content and active.source_sha256 == source_sha256:
            raise AppError(
                ErrorCode.OBJECT_VERSION_CONFLICT,
                f"上传文件内容与第 {active.batch_no} 批（{active.batch_label}）完全一致，请确认是否重复提交",
                detail={
                    "conflict_kind": "duplicate_batch_content",
                    "existing_batch_no": active.batch_no,
                    "existing_batch_label": active.batch_label,
                },
            )

    current_rows = sum(b.row_count for b in active_batches)
    next_total_rows = current_rows + clean_frame.height
    if next_total_rows > limits.source_max_rows:
        raise AppError(ErrorCode.ANALYSIS_LIMIT, "累计文件数据集行数超出租户输入上限，请拆分或缩小范围")

    # 按声明的规范列顺序落盘，确保跨批次列顺序颠倒不改变结构或计算结果
    canonical_frame = clean_frame.select(list(declared_cols))
    canonical_buf = io.BytesIO()
    canonical_frame.write_parquet(canonical_buf)
    canonical_parquet = canonical_buf.getvalue()

    batch_id = uuid4()
    next_input_version = definition.file.input_version + 1
    next_dataset_version = dataset.version + 1

    final_path: Path | None = None
    try:
        stored_file, final_path = await files_service.store_generated(
            db,
            platform,
            tenant_id=ctx.tenant_id,
            category=FileCategory.BUSINESS_ATTACHMENT,
            owner_account_id=ctx.require_human_account_id(),
            owner_employee_id=ctx.employee_id,
            filename=f"dataset_{dataset_id.hex[:8]}_b{next_batch_no}.parquet",
            mime_type="application/vnd.apache.parquet",
            data=canonical_parquet,
            storage_root=settings.file_storage_root,
            bound_object_type="analysis_file_batch",
            bound_object_id=str(batch_id),
            now=now,
        )

        batch = AnalysisFileBatch(
            id=batch_id,
            dataset_id=dataset_id,
            batch_no=next_batch_no,
            batch_label=clean_label,
            input_version=next_input_version,
            status=AnalysisFileBatchStatus.ACTIVE.value,
            original_filename=clean_orig_name,
            file_format=persisted_fmt,
            source_sha256=source_sha256,
            stored_file_id=stored_file.id,
            row_count=canonical_frame.height,
            column_schema=declared_cols,
            uploaded_by_employee_id=ctx.employee_id,
            created_at=now,
        )
        db.add(batch)

        updated_file = definition.file.model_copy(
            update={
                "input_version": next_input_version,
                "batch_count": len(active_batches) + 1,
                "total_rows": next_total_rows,
            }
        )
        dataset.definition = definition.model_copy(update={"file": updated_file}).model_dump(mode="json")
        dataset.version = next_dataset_version
        await db.flush()

        await write_tenant_audit(
            db,
            action=TenantAuditAction.ANALYSIS_FILE_BATCH_APPEND,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=ctx.require_human_account_id(),
            actor_employee_id=ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="analysis_dataset",
            target_id=dataset_id,
            detail={
                "batch_no": next_batch_no,
                "input_version": next_input_version,
                "row_count": canonical_frame.height,
                "file_format": persisted_fmt,
                "source_sha256": source_sha256,
                "stored_file_id": str(stored_file.id),
            },
        )
        await enqueue_source_update_schedules_in_tx(
            db,
            tenant_id=ctx.tenant_id,
            dataset_id=dataset_id,
            source_version=next_input_version,
            actor_account_id=ctx.require_human_account_id(),
            actor_employee_id=ctx.employee_id,
            clock=clock,
        )
        await db.commit()
    except BaseException:
        if final_path is not None:
            with contextlib.suppress(OSError):
                final_path.unlink()
        raise

    return dto.FileBatchChange(
        dataset_id=dataset_id,
        version=next_dataset_version,
        input_version=next_input_version,
        batch_id=batch_id,
        batch_no=next_batch_no,
        row_count=canonical_frame.height,
        total_rows=next_total_rows,
    )


async def delete_dataset_batch(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    dataset_id: UUID,
    batch_id: UUID,
    version: int,
    clock: UtcClock,
) -> dto.FileBatchChange:
    """删除持久化文件数据集中的指定批次并释放其底层存储文件（不可删空最后一个活跃批次）。"""
    ctx = (
        await enter_tenant_write_guard(ctx, platform, db, required_permission=ANALYSIS_DATASET_MANAGE, clock=clock)
    ).ctx
    _require_perm(ctx, ANALYSIS_DATASET_READ)
    now = read_clock(clock)

    dataset = await db.get(AnalysisDataset, dataset_id, with_for_update=True)
    if dataset is None:
        raise AppError(ErrorCode.NOT_FOUND, "数据集不存在")
    definition = dto.DatasetDefinition.model_validate(dataset.definition)
    if definition.file is None:
        raise AppError(ErrorCode.VALIDATION_FAILED, "仅持久化文件数据集支持批次删除")
    if dataset.project_id is not None:
        proj = await evaluate_project_access(db, ctx=ctx, project_id=dataset.project_id)
        if not proj.can_read:
            raise AppError(ErrorCode.NOT_FOUND, "数据集不存在")
        if not proj.can_edit_assets:
            raise AppError(ErrorCode.PERMISSION_DENIED, "无权管理该项目下的文件数据集批次")
    elif dataset.owner_employee_id != ctx.employee_id:
        # BL-056：非所有者不得仅凭 ANALYSIS_DATASET_MANAGE 删除他人私有独立文件数据集批次。
        file_cols = list(definition.file.columns)
        read_access = await evaluate_dataset_access(
            db,
            ctx=ctx,
            dataset=dataset,
            target_project_id=None,
            required_operation="read",
            all_columns=file_cols,
        )
        if not read_access.allowed:
            raise AppError(ErrorCode.NOT_FOUND, "数据集不存在")
        edit_access = await evaluate_dataset_access(
            db,
            ctx=ctx,
            dataset=dataset,
            target_project_id=None,
            required_operation="edit",
            all_columns=file_cols,
        )
        if not edit_access.allowed:
            raise AppError(ErrorCode.PERMISSION_DENIED, "无权删除他人私有独立文件数据集批次")
    if dataset.version != version:
        raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "数据集版本已变更，请刷新后重试")

    active_batches = (
        await db.scalars(
            sa.select(AnalysisFileBatch)
            .where(
                AnalysisFileBatch.dataset_id == dataset_id,
                AnalysisFileBatch.status == AnalysisFileBatchStatus.ACTIVE.value,
            )
            .order_by(AnalysisFileBatch.batch_no.asc())
        )
    ).all()
    target = next((b for b in active_batches if b.id == batch_id), None)
    if target is None:
        raise AppError(ErrorCode.NOT_FOUND, "文件批次不存在或已删除")
    if len(active_batches) <= 1:
        raise AppError(ErrorCode.VALIDATION_FAILED, "不能删除最后一个活跃批次，请直接删除数据集或先追加替代批次")

    target.status = AnalysisFileBatchStatus.DELETED.value
    target.deleted_at = now
    await files_service.release_bound_files(
        db,
        tenant_id=ctx.tenant_id,
        object_type="analysis_file_batch",
        object_id=str(target.id),
        now=now,
    )

    remaining = [b for b in active_batches if b.id != batch_id]
    next_input_version = definition.file.input_version + 1
    next_dataset_version = dataset.version + 1
    next_total_rows = sum(b.row_count for b in remaining)
    updated_file = definition.file.model_copy(
        update={
            "input_version": next_input_version,
            "batch_count": len(remaining),
            "total_rows": next_total_rows,
        }
    )
    dataset.definition = definition.model_copy(update={"file": updated_file}).model_dump(mode="json")
    dataset.version = next_dataset_version
    await db.flush()

    await write_tenant_audit(
        db,
        action=TenantAuditAction.ANALYSIS_FILE_BATCH_DELETE,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=ctx.require_human_account_id(),
        actor_employee_id=ctx.employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="analysis_dataset",
        target_id=dataset_id,
        detail={
            "batch_no": target.batch_no,
            "input_version": next_input_version,
            "stored_file_id": str(target.stored_file_id),
        },
    )
    # BL-018（ADR 0027）：删除批次递增 input_version 视为有效数据源变更，在同事务提交前幂等触发下游 source_update 调度。
    await enqueue_source_update_schedules_in_tx(
        db,
        tenant_id=ctx.tenant_id,
        dataset_id=dataset_id,
        source_version=next_input_version,
        actor_account_id=ctx.require_human_account_id(),
        actor_employee_id=ctx.employee_id,
        clock=clock,
    )
    await db.commit()
    return dto.FileBatchChange(
        dataset_id=dataset_id,
        version=next_dataset_version,
        input_version=next_input_version,
        batch_id=target.id,
        batch_no=target.batch_no,
        row_count=0,
        total_rows=next_total_rows,
    )


async def release_all_dataset_file_batches(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    dataset_id: UUID,
    now: datetime,
) -> int:
    """删除文件数据集时释放其全部批次绑定的租户存储文件，交由留存机制回收配额。"""
    batches = (await db.scalars(sa.select(AnalysisFileBatch).where(AnalysisFileBatch.dataset_id == dataset_id))).all()
    released = 0
    for batch in batches:
        released += await files_service.release_bound_files(
            db,
            tenant_id=tenant_id,
            object_type="analysis_file_batch",
            object_id=str(batch.id),
            now=now,
        )
    return released


async def resolve_file_dataset_parquet_sources(
    ctx: TenantContext,
    db: AsyncSession,
    *,
    dataset_id: UUID,
    binding: dto.FileBinding,
    settings: Settings,
    max_rows: int,
    check_cancelled: Callable[[], None] | None = None,
    run_sync: Callable[[Callable[[], Any]], Awaitable[Any]] | None = None,
) -> tuple[tuple[Path, ...], pl.Schema, int]:
    """流式校验活跃批次 Parquet 文件的绑定关系与 SHA-256，核验列结构与总行数上限后返回受控只读路径。"""
    schema = pl.Schema({k: pl.Float64 if v == "measure" else pl.String for k, v in binding.columns.items()})
    batches = (
        await db.scalars(
            sa.select(AnalysisFileBatch)
            .where(
                AnalysisFileBatch.dataset_id == dataset_id,
                AnalysisFileBatch.status == AnalysisFileBatchStatus.ACTIVE.value,
            )
            .order_by(AnalysisFileBatch.batch_no.asc())
        )
    ).all()
    if not batches:
        raise AppError(ErrorCode.VALIDATION_FAILED, "文件数据集缺少可用活跃批次")

    canonical_cols = list(binding.columns)
    verified_paths: list[Path] = []
    total_rows = 0

    for batch in batches:
        if check_cancelled is not None:
            check_cancelled()
        verified = await files_service.verify_and_resolve_bound_file_path(
            db,
            tenant_id=ctx.tenant_id,
            file_id=batch.stored_file_id,
            object_type="analysis_file_batch",
            object_id=str(batch.id),
            storage_root=settings.file_storage_root,
            check_cancelled=check_cancelled,
            run_sync=run_sync,
        )

        def _inspect_parquet(target_path: Path = verified.path) -> int:
            lf = pl.scan_parquet(target_path)
            part_schema = lf.collect_schema()
            if any(col not in part_schema for col in canonical_cols):
                raise AppError(ErrorCode.INTERNAL_ERROR, "文件数据集批次列结构与定义不一致")
            return int(lf.select(pl.len()).collect().item())

        try:
            part_rows = await (
                run_sync(_inspect_parquet) if run_sync is not None else asyncio.to_thread(_inspect_parquet)
            )
        except AppError:
            raise
        except pl.exceptions.PolarsError as exc:
            raise AppError(ErrorCode.INTERNAL_ERROR, "文件数据集批次数据格式损坏") from exc

        total_rows += part_rows
        if total_rows > max_rows:
            raise AppError(ErrorCode.ANALYSIS_LIMIT, "分析输入超过行数上限")
        verified_paths.append(verified.path)

    return tuple(verified_paths), schema, total_rows


async def scan_file_dataset_lazy(
    ctx: TenantContext,
    db: AsyncSession,
    *,
    dataset_id: UUID,
    binding: dto.FileBinding,
    settings: Settings,
    max_rows: int,
    structure_only: bool = False,
) -> pl.LazyFrame:
    """以 Polars LazyFrame 惰性扫描持久化文件数据集的全部活跃 Parquet 批次（不整表物化入内存）。"""
    schema = pl.Schema({k: pl.Float64 if v == "measure" else pl.String for k, v in binding.columns.items()})
    if structure_only:
        return pl.DataFrame(schema=schema).lazy()

    paths, canonical_schema, _ = await resolve_file_dataset_parquet_sources(
        ctx,
        db,
        dataset_id=dataset_id,
        binding=binding,
        settings=settings,
        max_rows=max_rows,
    )
    canonical_cols = list(binding.columns)
    scans = [pl.scan_parquet(p).select(canonical_cols).cast(canonical_schema) for p in paths]
    return pl.concat(scans, how="vertical") if len(scans) > 1 else scans[0]


async def load_file_dataset_frame(
    ctx: TenantContext,
    db: AsyncSession,
    *,
    dataset_id: UUID,
    binding: dto.FileBinding,
    settings: Settings,
    max_rows: int,
    structure_only: bool = False,
) -> pl.DataFrame:
    """从租户隔离存储按批次序号流式校验 SHA-256 并以流式惰性扫描读入规范 DataFrame。"""
    lazy = await scan_file_dataset_lazy(
        ctx,
        db,
        dataset_id=dataset_id,
        binding=binding,
        settings=settings,
        max_rows=max_rows,
        structure_only=structure_only,
    )
    try:
        return lazy.collect(engine="streaming")
    except pl.exceptions.PolarsError as exc:
        raise AppError(ErrorCode.INTERNAL_ERROR, "文件数据集批次数据格式损坏") from exc
