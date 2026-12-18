"""正式画布与改图提案共用的数据授权、草稿校验与结构推导。内部实现不单独注册 AI 工具。"""

import asyncio
import contextlib
import logging
import os
import re
import shutil
import tempfile
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace as _dc_replace
from pathlib import Path
from time import monotonic
from typing import Any, Literal
from uuid import UUID, uuid4

import polars as pl
import sqlalchemy as sa
from pydantic import TypeAdapter, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import TenantContext
from app.auth.analysis_access import (
    EffectiveDatasetAccess,
    ProjectAccessResult,
    access_covers_baseline,
    apply_dataset_row_and_field_policy,
    apply_dataset_row_and_field_policy_lazy,
    evaluate_dataset_access,
    evaluate_policies_in_memory,
    evaluate_project_access,
    evaluate_projects_access,
    load_dataset_policies_map,
)
from app.auth.analysis_shares import (
    DENIED_ASSET_CAPABILITIES,
    AssetCapabilities,
    SubjectMemberships,
    evaluate_internal_shares_batch,
    load_subject_memberships,
    merge_capabilities,
)
from app.auth.authorization import scope_filter_all
from app.auth.guard import UtcClock, read_clock, utc_now
from app.auth.object_access import (
    check_object_access,
    check_objects_access,
    load_employee_department_sets,
)
from app.auth.permissions import (
    ANALYSIS_CANVAS_EXECUTE,
    ANALYSIS_CANVAS_MANAGE,
    ANALYSIS_CANVAS_READ,
    ANALYSIS_DATASET_MANAGE,
    ANALYSIS_DATASET_READ,
    ANALYSIS_PYTHON_AUTHOR,
    ORG_DEPARTMENT_READ,
    USER_EMPLOYEE_READ,
)
from app.core.config_registry import (
    ANALYSIS_MAX_ROWS_KEY,
    ANALYSIS_MEMORY_MB_KEY,
    ANALYSIS_MIN_GROUP_SIZE_KEY,
    ANALYSIS_PER_TENANT_KEY,
    ANALYSIS_PER_USER_KEY,
    ANALYSIS_SOURCE_MAX_ROWS_KEY,
    ANALYSIS_SPILL_MAX_MB_KEY,
    ANALYSIS_THREADS_KEY,
    ANALYSIS_TIMEOUT_SECONDS_KEY,
)
from app.core.config_store import get_tenant_config_value
from app.core.errors import AppError, ErrorCode
from app.core.secret_box import SecretBox
from app.core.settings import Settings
from app.db.tenant.analysis import (
    AnalysisCanvas,
    AnalysisDataset,
    AnalysisDraft,
    AnalysisRuleKind,
    AnalysisRuleSet,
    AnalysisRuleVersion,
    AnalysisShareAssetType,
    AnalysisSubflow,
    DatasetRowScopeMode,
)
from app.db.tenant.departments import Department
from app.db.tenant.employees import Employee, EmployeeType
from app.db.tenant.object_grants import ObjectGrantObjectType
from app.engine.analytics.combine import CombinationError
from app.engine.analytics.execution import Execution, lineage
from app.engine.analytics.formula import formula_function_specs
from app.engine.analytics.graph import Address as _Address
from app.engine.analytics.graph import Issue, PlanGraph, _subflow_has_code_node
from app.engine.analytics.isolated_plan import Progress, run, run_node_diff
from app.engine.analytics.isolation import Cancelled, IsolationError, Job, LimitExceeded, WorkerCrashed
from app.engine.analytics.node_diff import NodeDiffRequestedCategory, NodeDiffResultPayload
from app.engine.analytics.nodes import (
    LOCAL_EXCEL_DEPARTMENT,
    LOCAL_EXCEL_DOMAIN,
    DatasetNode,
    ExcelNode,
    JoinNode,
    Node,
    OrgMatchNode,
    PythonNode,
    SourceNode,
    SqlNode,
    StandardizeNode,
    SubflowNode,
    UnionNode,
    registry,
)
from app.engine.analytics.org_match import OrgMatchError
from app.engine.analytics.out_of_core import (
    OutOfCoreConfig,
    OutOfCoreError,
    OutOfCoreWorkspace,
    StagedSource,
    node_config_supports_out_of_core,
)
from app.engine.analytics.plan import Parameter, Plan, State, digest
from app.engine.analytics.processing import (
    ProcessingError,
)
from app.engine.analytics.python_sandbox import PersonReductionError
from app.engine.analytics.readonly_pg import MAX_SOURCE_TABLE_ROWS
from app.engine.analytics.rules import StandardizationRuleItem
from app.engine.analytics.sandbox import (
    DEPARTMENT_KEY,
    DEPARTMENT_MATCH,
    DEPARTMENT_NAME,
    ROW_DEPARTMENT,
    Limits,
    ScopeKind,
    View,
)
from app.modules.analysis import excel, runs
from app.modules.analysis import schemas as dto
from app.modules.analysis.dataset_meta import (
    _READ as _READ,
)
from app.modules.analysis.dataset_meta import (
    BUILTIN_FIELDS as BUILTIN_FIELDS,
)
from app.modules.analysis.dataset_meta import (
    DATASET_OBJECT as DATASET_OBJECT,
)
from app.modules.analysis.dataset_meta import (
    all_columns_for_definition as all_columns_for_definition,
)
from app.modules.analysis.dataset_meta import (
    builtin_fields_for_kind as builtin_fields_for_kind,
)
from app.modules.analysis.dataset_meta import (
    external_fields_for_binding as external_fields_for_binding,
)
from app.modules.analysis.dataset_meta import (
    field_metadata_for_definition as field_metadata_for_definition,
)
from app.modules.analysis.dataset_meta import (
    file_fields_for_binding as file_fields_for_binding,
)
from app.modules.analysis.dataset_meta import (
    has_permission as has_permission,
)
from app.modules.analysis.dataset_meta import (
    readable as readable,
)
from app.modules.analysis.dataset_meta import (
    visible_fields_for_definition as visible_fields_for_definition,
)
from app.modules.analysis.derived_storage import (
    load_derived_dataset_frame,
    resolve_derived_dataset_parquet_source,
)
from app.modules.analysis.file_datasets_service import (
    load_file_dataset_frame,
    resolve_file_dataset_parquet_sources,
)
from app.modules.analysis.node_evidence import (
    EvidenceContext,
    build_source_version_ref,
    fallback_evidence_context,
)
from app.modules.analysis.org_match_service import load_org_match_lookups
from app.modules.analysis.results import PortResults
from app.modules.analysis.schemas import (
    Classification,
    DatasetDefinition,
    ExternalBinding,
)
from app.modules.data_sources.service import (
    extract_analysis_columns,
    extract_analysis_columns_adaptive,
)


def _apply_policy_or_error(
    frame: pl.DataFrame,
    access: EffectiveDatasetAccess,
    *,
    allowed_department_ids: frozenset[str] | None = None,
    department_id_column: str | None = None,
    preserve_internal_columns: tuple[str, ...] = (),
) -> pl.DataFrame:
    """执行五级策略裁剪并将任何策略缺失/失效异常统一转为稳定业务错误码，禁止泄漏裸 ValueError 返回 500。"""
    try:
        return apply_dataset_row_and_field_policy(
            frame,
            access,
            allowed_department_ids=allowed_department_ids,
            department_id_column=department_id_column,
            preserve_internal_columns=preserve_internal_columns,
        )
    except ValueError as exc:
        if not access.allowed:
            raise AppError(ErrorCode.PERMISSION_DENIED, str(exc)) from exc
        raise AppError(ErrorCode.VALIDATION_FAILED, str(exc)) from exc


def _apply_policy_lazy_or_error(
    lazy: pl.LazyFrame,
    access: EffectiveDatasetAccess,
    *,
    allowed_department_ids: frozenset[str] | None = None,
    department_id_column: str | None = None,
    preserve_internal_columns: tuple[str, ...] = (),
) -> pl.LazyFrame:
    """在 LazyFrame 上构建五级策略裁剪并将策略异常统一转为稳定业务错误码。"""
    try:
        return apply_dataset_row_and_field_policy_lazy(
            lazy,
            access,
            allowed_department_ids=allowed_department_ids,
            department_id_column=department_id_column,
            preserve_internal_columns=preserve_internal_columns,
        )
    except ValueError as exc:
        if not access.allowed:
            raise AppError(ErrorCode.PERMISSION_DENIED, str(exc)) from exc
        raise AppError(ErrorCode.VALIDATION_FAILED, str(exc)) from exc


def plan_supports_out_of_core(graph: PlanGraph) -> bool:
    """判断分析执行图是否全部由受控外存算子组成（严格排除临时 Excel 及不支持外存的算子或正则替换子集）。"""
    has_dataset = False
    for node in graph.order:
        if not node_config_supports_out_of_core(node):
            return False
        if isinstance(node, DatasetNode):
            has_dataset = True
    return has_dataset


def dimensions(fields: dict[str, Classification]) -> list[str]:
    return [k for k, v in fields.items() if v == "dimension"]


def _validate_keys(frame: pl.DataFrame, column: str, allowed: list[str]) -> None:
    keys = frame[column].cast(pl.String)
    if keys.null_count() or keys.str.strip_chars().eq("").any() or not keys.is_in(allowed).all():
        raise AppError(ErrorCode.VALIDATION_FAILED, "存在无法映射的部门或工号，请核对整张表")


def _integer(ctx: TenantContext, key: str) -> int:
    value = get_tenant_config_value(key, ctx.tenant_id)
    if type(value) is not int:
        raise RuntimeError(f"分析配置 {key} 无效")
    return value


def analysis_limits(ctx: TenantContext) -> Limits:
    def integer(key: str) -> int:
        return _integer(ctx, key)

    return Limits(
        threshold=integer(ANALYSIS_MIN_GROUP_SIZE_KEY),
        memory_mb=integer(ANALYSIS_MEMORY_MB_KEY),
        threads=integer(ANALYSIS_THREADS_KEY),
        timeout_seconds=integer(ANALYSIS_TIMEOUT_SECONDS_KEY),
        max_rows=integer(ANALYSIS_MAX_ROWS_KEY),
        source_max_rows=integer(ANALYSIS_SOURCE_MAX_ROWS_KEY),
        per_user=integer(ANALYSIS_PER_USER_KEY),
        per_tenant=integer(ANALYSIS_PER_TENANT_KEY),
        spill_max_mb=integer(ANALYSIS_SPILL_MAX_MB_KEY),
    )


async def _with_department_labels(ctx: TenantContext, db: AsyncSession, frame: pl.DataFrame) -> pl.DataFrame:
    """只在获授权的部门和上级间判重，短码只取决于部门编号，分区不依赖展示名。"""
    if frame.is_empty():
        return frame.with_columns(pl.lit(None, dtype=pl.String).alias(k) for k in (DEPARTMENT_NAME, DEPARTMENT_MATCH))
    visible = (
        sa.select(Department.id, Department.name, Department.parent_id)
        .where(scope_filter_all(ctx, (ORG_DEPARTMENT_READ,), domain_column=Department.id, owner_column=sa.null()))
        .cte()
    )
    parent = visible.alias("parent")
    unique = sa.func.count().over(partition_by=visible.c.name) == 1
    qualified = visible.c.name + "（" + parent.c.name + "）"
    labels = (
        sa.select(
            visible.c.id,
            visible.c.name,
            unique.label("plain"),
            parent.c.id.is_not(None).label("parent_visible"),
            sa.case((unique, visible.c.name), else_=sa.func.coalesce(qualified, visible.c.name)).label("label"),
        )
        .outerjoin(parent, visible.c.parent_id == parent.c.id)
        .cte()
    )
    counted = sa.select(labels, sa.func.count().over(partition_by=labels.c.label).label("copies")).cte()
    key = sa.cast(counted.c.id, sa.String)
    suffix = sa.func.left(sa.func.encode(sa.func.sha256(sa.cast(key, sa.LargeBinary)), "hex"), 6)
    label = sa.case(
        (counted.c.plain | (counted.c.parent_visible & (counted.c.copies == 1)), counted.c.label),
        else_=counted.c.label + " · " + suffix,
    )
    rows = await db.execute(sa.select(key, label, counted.c.name))
    lookup = pl.DataFrame(
        rows.all(), schema=dict.fromkeys((DEPARTMENT_KEY, DEPARTMENT_NAME, DEPARTMENT_MATCH), pl.String), orient="row"
    )
    try:
        return frame.join(lookup, on=DEPARTMENT_KEY, how="left", validate="m:1")
    except pl.exceptions.PolarsError as exc:
        raise AppError(ErrorCode.VALIDATION_FAILED, "部门编号与展示名称映射无效") from exc


async def external_view(
    ctx: TenantContext,
    db: AsyncSession,
    binding: ExternalBinding,
    box: SecretBox,
    settings: Settings,
    execution_permissions: tuple[str, ...] = (),
    *,
    structure_only: bool = False,
    validate_only: bool = False,
    policy_access: EffectiveDatasetAccess | None = None,
    dataset_id: UUID | None = None,
) -> tuple[pl.DataFrame, frozenset[str]]:
    """建集及执行共用整表核验，在同一份数据上完成范围裁剪，映射键不对外显示。"""
    dept = binding.department_id_column
    emp = binding.employee_no_column
    if emp and (
        DEPARTMENT_KEY in (emp, dept)
        or binding.columns.get(DEPARTMENT_KEY) == "measure"
        or DEPARTMENT_NAME in (emp, dept)
        or binding.columns.get(DEPARTMENT_NAME) == "measure"
    ):
        raise AppError(ErrorCode.VALIDATION_FAILED, "涉人外表字段与系统部门列冲突")
    extra_scope_cols: list[str] = []
    if policy_access and not policy_access.uses_legacy_object_grants:
        grant_groups = tuple(g.row_scope_group for g in policy_access.policy_grants if g.row_scope_group is not None)
        for grp in (*policy_access.allowed_row_groups, *policy_access.denied_row_groups, *grant_groups):
            for flt in grp.filters:
                if (
                    flt.column not in binding.columns
                    and flt.column not in (dept, emp)
                    and flt.column not in extra_scope_cols
                ):
                    extra_scope_cols.append(flt.column)
    timeout = int(analysis_limits(ctx).timeout_seconds)
    # BL-044：无部门列非涉人外表仅建集核验（validate_only）时走 schema_only 探测，禁止全量抽数触发超限或慢查。
    deptless_validate_only = validate_only and not binding.person_related and not dept
    frame = await extract_analysis_columns(
        db,
        tenant_id=ctx.tenant_id,
        source_id=binding.source_id,
        secret_box=box,
        settings=settings,
        table=binding.table,
        columns=[*binding.columns, *(k for k in (dept, emp) if k), *extra_scope_cols],
        timeout=timeout,
        max_rows=min(_integer(ctx, ANALYSIS_SOURCE_MAX_ROWS_KEY), MAX_SOURCE_TABLE_ROWS),
        schema_only=structure_only or deptless_validate_only,
    )
    for col, kind in binding.columns.items():
        if kind == "measure" and not frame.schema[col].is_numeric():
            raise AppError(ErrorCode.VALIDATION_FAILED, "度量必须为数值列")
    if deptless_validate_only and not structure_only:
        return frame.clear(), frozenset()
    if emp:
        frame = frame.drop([k for k in (DEPARTMENT_KEY, DEPARTMENT_NAME) if k in frame.columns])
    if structure_only:
        frame = (
            frame.with_columns(
                pl.lit(None, dtype=pl.String).alias(k) for k in (DEPARTMENT_KEY, DEPARTMENT_NAME, DEPARTMENT_MATCH)
            )
            if emp
            else frame.with_columns(pl.lit(None, dtype=pl.String).alias(ROW_DEPARTMENT))
        )
        if policy_access and not policy_access.uses_legacy_object_grants:
            dept_col = DEPARTMENT_KEY if emp else (dept or ROW_DEPARTMENT)
            preserve = tuple(
                k for k in (emp, dept, DEPARTMENT_KEY, DEPARTMENT_NAME, DEPARTMENT_MATCH, ROW_DEPARTMENT) if k
            )
            frame = _apply_policy_or_error(
                frame,
                policy_access,
                allowed_department_ids=frozenset(),
                department_id_column=dept_col,
                preserve_internal_columns=preserve,
            )
        return frame, frozenset()
    if emp:
        members = sa.select(Employee.employee_no).where(
            Employee.employee_no.is_not(None),
            Employee.employee_type == EmployeeType.MEMBER.value,
            Employee.primary_department_id.is_not(None),
        )
        _validate_keys(frame, emp, [str(n) for n in await db.scalars(members)])
        if dept:
            pairs = await db.execute(members.add_columns(sa.cast(Employee.primary_department_id, sa.String)))
            mapping = dict(pairs.all())
            expected = frame[emp].cast(pl.String).replace_strict(mapping, return_dtype=pl.String)
            if not expected.eq_missing(frame[dept].cast(pl.String)).all():
                raise AppError(ErrorCode.VALIDATION_FAILED, "工号对应的主部门与部门列不一致")
        permitted = (
            members.add_columns(sa.cast(Employee.primary_department_id, sa.String))
            .join(Department, Employee.primary_department_id == Department.id)
            .where(
                scope_filter_all(ctx, (ORG_DEPARTMENT_READ,), domain_column=Department.id, owner_column=sa.null()),
                scope_filter_all(
                    ctx,
                    (ANALYSIS_DATASET_READ, USER_EMPLOYEE_READ, *execution_permissions),
                    domain_column=Employee.primary_department_id,
                    owner_column=Employee.id,
                ),
            )
        )
        keys = dict((await db.execute(permitted)).all())
        employee_no = pl.col(emp).cast(pl.String)
        frame = frame.filter(employee_no.is_in(list(keys)))
        if dept:
            # 部门列已与主部门逐行核对，沿用部门映射时的逐域交集。
            visible = sa.select(sa.cast(Department.id, sa.String)).where(
                scope_filter_all(
                    ctx,
                    (ANALYSIS_DATASET_READ, ORG_DEPARTMENT_READ, *execution_permissions),
                    domain_column=Department.id,
                    owner_column=sa.null(),
                )
            )
            frame = frame.filter(pl.col(dept).cast(pl.String).is_in(list(await db.scalars(visible))))
        frame = frame.with_columns(employee_no.replace_strict(keys, return_dtype=pl.String).alias(DEPARTMENT_KEY))
        labeled = await _with_department_labels(ctx, db, frame)
        allowed_depts = frozenset(keys.values())
        if policy_access and not policy_access.uses_legacy_object_grants:
            if policy_access.allowed_department_ids is not None:
                allowed_depts = allowed_depts & policy_access.allowed_department_ids
            if policy_access.denied_department_ids:
                allowed_depts = allowed_depts - policy_access.denied_department_ids
            labeled = _apply_policy_or_error(
                labeled,
                policy_access,
                allowed_department_ids=allowed_depts,
                department_id_column=DEPARTMENT_KEY,
                preserve_internal_columns=(emp, DEPARTMENT_KEY, DEPARTMENT_NAME, DEPARTMENT_MATCH),
            )
        return labeled, allowed_depts

    # 非涉人外部表：支持五级策略（显式整表 / 业务键限行 / 部门域等效）与既有部门域过渡路径。
    if (
        policy_access is not None
        and not policy_access.uses_legacy_object_grants
        and policy_access.row_scope_mode in {DatasetRowScopeMode.ALL_ROWS, DatasetRowScopeMode.BUSINESS_KEY}
    ):
        filtered = _apply_policy_or_error(
            frame,
            policy_access,
            department_id_column=dept,
            preserve_internal_columns=(ROW_DEPARTMENT,),
        )
        scope_tag = f"scope:{dataset_id or binding.source_id}"
        tagged = filtered.with_columns(pl.lit(scope_tag, dtype=pl.String).alias(ROW_DEPARTMENT))
        return tagged, frozenset({scope_tag})

    if not dept:
        raise AppError(ErrorCode.VALIDATION_FAILED, "缺少部门映射或显式业务范围策略")
    departments = sa.select(sa.cast(Department.id, sa.String))
    _validate_keys(frame, dept, [str(n) for n in await db.scalars(departments)])
    visible = departments.where(
        scope_filter_all(
            ctx,
            (ANALYSIS_DATASET_READ, ORG_DEPARTMENT_READ, *execution_permissions),
            domain_column=Department.id,
            owner_column=sa.null(),
        )
    )
    allowed = frozenset(str(key) for key in await db.scalars(visible))
    if policy_access is not None and not policy_access.uses_legacy_object_grants:
        if policy_access.allowed_department_ids is not None:
            allowed = allowed & policy_access.allowed_department_ids
        if policy_access.denied_department_ids:
            allowed = allowed - policy_access.denied_department_ids
        filtered = _apply_policy_or_error(
            frame,
            policy_access,
            allowed_department_ids=allowed,
            department_id_column=dept,
            preserve_internal_columns=(dept,),
        )
        department = pl.col(dept).cast(pl.String)
        return filtered.with_columns(department.alias(ROW_DEPARTMENT)), allowed
    department = pl.col(dept).cast(pl.String)
    return frame.lazy().filter(department.is_in(list(allowed))).with_columns(
        department.alias(ROW_DEPARTMENT)
    ).collect(), allowed


def _policy_restricted(policy_access: EffectiveDatasetAccess) -> bool:
    if policy_access.uses_legacy_object_grants:
        return False
    return bool(
        policy_access.row_scope_mode is DatasetRowScopeMode.BUSINESS_KEY
        or policy_access.hidden_columns
        or policy_access.masked_columns
        or policy_access.partially_hidden_columns
        or policy_access.denied_row_groups
        or policy_access.denied_department_ids
        or policy_access.allowed_department_ids is not None
    )


def _input(
    ctx: TenantContext,
    frame: pl.DataFrame,
    fields: dict[str, Classification],
    key: str | None,
    allowed: frozenset[str],
    *,
    scope_kind: ScopeKind = "department_domain",
    combine_allowed: bool = True,
    cross_source_combine: bool = False,
    code_allowed: bool = True,
    restricted: bool = False,
) -> tuple[View, Limits]:
    measures = frozenset(k for k, v in fields.items() if v == "measure")
    # 固定分区由定义决定，调用者无法用两套相邻的分区反推小组。
    try:
        return View(
            "dataset",
            frame,
            measures,
            tuple(dimensions(fields)),
            key,
            ctx.tenant_id,
            DEPARTMENT_KEY if key else ROW_DEPARTMENT,
            allowed,
            scope_kind=scope_kind,
            combine_allowed=combine_allowed,
            cross_source_combine=cross_source_combine,
            code_allowed=code_allowed,
            restricted=restricted,
        ), analysis_limits(ctx)
    except ValueError as exc:
        # View 的校验错误只含固定描述，不包含列值。
        raise AppError(ErrorCode.VALIDATION_FAILED, str(exc)) from exc
    except pl.exceptions.PolarsError as exc:
        raise AppError(ErrorCode.VALIDATION_FAILED, "数据集列结构或类型无效") from exc


async def _authorize_dataset(
    ctx: TenantContext,
    db: AsyncSession,
    dataset_id: UUID,
    *,
    structure_only: bool = False,
    project_id: UUID | None = None,
    policy_override: EffectiveDatasetAccess | None = None,
    require_code_operation: bool = False,
    require_combine_operation: bool = False,
) -> tuple[AnalysisDataset, DatasetDefinition, EffectiveDatasetAccess, bool, bool, bool]:
    """统一核验数据集读取、五级策略与 code/combine 操作授权（供内存路径与外存通道共用）。"""
    row = await db.get(AnalysisDataset, dataset_id)
    if row is None or not has_permission(ctx, ANALYSIS_DATASET_READ):
        raise AppError(ErrorCode.NOT_FOUND, "数据集不可用")
    definition = DatasetDefinition.model_validate(row.definition)
    kind = definition.kind
    all_cols = all_columns_for_definition(definition)
    if policy_override is not None:
        policy_access = policy_override
    else:
        required_op = "read" if structure_only else "run"
        policy_access = await evaluate_dataset_access(
            db,
            ctx=ctx,
            dataset=row,
            target_project_id=project_id,
            required_operation=required_op,
            all_columns=all_cols,
        )
    if not policy_access.allowed:
        raise AppError(ErrorCode.PERMISSION_DENIED, "无权访问该数据集")
    if policy_access.uses_legacy_object_grants:
        access = await check_object_access(
            db,
            ctx=ctx,
            object_type=DATASET_OBJECT,
            object_id=row.id,
            owner_employee_id=row.owner_employee_id,
            manage_permission=ANALYSIS_DATASET_MANAGE,
        )
        if not access.can_read:
            raise AppError(ErrorCode.PERMISSION_DENIED, "无权访问该数据集")
    if not readable(ctx, definition, policy_access=policy_access):
        raise AppError(ErrorCode.PERMISSION_DENIED, "无权访问该数据集")

    # 数据集级 code / combine 操作授权核验：非旧对象授权数据集流向 SQL/Python 或跨来源组合前，
    # 必须证明目标操作授权完整覆盖当前有效行列范围与可见字段等级（防止同行隐藏/脱敏与明文跨策略拼接）。
    is_person_source = bool(definition.external and definition.external.employee_no_column) or kind == "employees"
    if policy_access.uses_legacy_object_grants:
        can_code = True
        can_combine_op = True
    else:
        can_code = "code" in policy_access.allowed_operations
        if require_code_operation and not can_code:
            code_access = await evaluate_dataset_access(
                db,
                ctx=ctx,
                dataset=row,
                target_project_id=project_id,
                required_operation="code",
                all_columns=all_cols,
            )
            can_code = code_access.allowed and access_covers_baseline(code_access, policy_access)
        if require_code_operation and not can_code and not structure_only:
            raise AppError(ErrorCode.PERMISSION_DENIED, "缺少依赖来源数据集的代码分析权限（code）")

        can_combine_op = "combine" in policy_access.allowed_operations
        if require_combine_operation and not can_combine_op:
            combine_access = await evaluate_dataset_access(
                db,
                ctx=ctx,
                dataset=row,
                target_project_id=project_id,
                required_operation="combine",
                all_columns=all_cols,
            )
            can_combine_op = combine_access.allowed and access_covers_baseline(combine_access, policy_access)
        if require_combine_operation and not can_combine_op and not structure_only and not is_person_source:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "所选数据源缺少跨来源组合授权（combine），无法关联、追加合并或执行组织匹配",
            )
    return row, definition, policy_access, can_code, can_combine_op, is_person_source


async def _load(
    ctx: TenantContext,
    db: AsyncSession,
    dataset_id: UUID,
    box: SecretBox,
    settings: Settings,
    execution_permissions: tuple[str, ...],
    *,
    structure_only: bool = False,
    project_id: UUID | None = None,
    policy_override: EffectiveDatasetAccess | None = None,
    require_code_operation: bool = False,
    require_combine_operation: bool = False,
) -> tuple[View, Limits]:
    row, definition, policy_access, can_code, can_combine_op, _is_person_source = await _authorize_dataset(
        ctx,
        db,
        dataset_id,
        structure_only=structure_only,
        project_id=project_id,
        policy_override=policy_override,
        require_code_operation=require_code_operation,
        require_combine_operation=require_combine_operation,
    )
    kind = definition.kind
    if binding := definition.external:
        frame, allowed = await external_view(
            ctx,
            db,
            binding,
            box,
            settings,
            execution_permissions,
            structure_only=structure_only,
            policy_access=policy_access,
            dataset_id=row.id,
        )
        external_fields = external_fields_for_binding(binding, policy_access=policy_access)
        if not external_fields:
            raise AppError(ErrorCode.PERMISSION_DENIED, "当前账号在该数据集上没有可见字段")
        fields = list(external_fields)
        if binding.employee_no_column:
            fields.extend([binding.employee_no_column, DEPARTMENT_KEY, DEPARTMENT_MATCH])
            return _input(
                ctx,
                frame.select(fields),
                external_fields,
                binding.employee_no_column,
                allowed,
                scope_kind="department_domain",
                combine_allowed=False,
                cross_source_combine=False,
                code_allowed=can_code,
                restricted=True,
            )
        fields.append(ROW_DEPARTMENT)
        if not policy_access.uses_legacy_object_grants and policy_access.row_scope_mode in {
            DatasetRowScopeMode.ALL_ROWS,
            DatasetRowScopeMode.BUSINESS_KEY,
        }:
            can_combine = can_combine_op
            return _input(
                ctx,
                frame.select(fields),
                external_fields,
                None,
                allowed,
                scope_kind="business_scope",
                combine_allowed=can_combine,
                cross_source_combine=can_combine,
                code_allowed=can_code,
                restricted=_policy_restricted(policy_access),
            )
        can_combine = True if policy_access.uses_legacy_object_grants else can_combine_op
        can_cross = False if policy_access.uses_legacy_object_grants else can_combine_op
        return _input(
            ctx,
            frame.select(fields),
            external_fields,
            None,
            allowed,
            scope_kind="department_domain",
            combine_allowed=can_combine,
            cross_source_combine=can_cross,
            code_allowed=can_code,
            restricted=_policy_restricted(policy_access),
        )

    if file_binding := definition.file:
        if policy_access.uses_legacy_object_grants or policy_access.requires_department_domain:
            raise AppError(ErrorCode.PERMISSION_DENIED, "文件数据集须通过显式整表或业务键策略授权")
        file_fields = file_fields_for_binding(file_binding, policy_access=policy_access)
        if not file_fields:
            raise AppError(ErrorCode.PERMISSION_DENIED, "当前账号在该数据集上没有可见字段")
        frame = await load_file_dataset_frame(
            ctx,
            db,
            dataset_id=row.id,
            binding=file_binding,
            settings=settings,
            max_rows=_integer(ctx, ANALYSIS_SOURCE_MAX_ROWS_KEY),
            structure_only=structure_only,
        )
        scope_tag = f"scope:{row.id}"
        frame = frame.with_columns(pl.lit(scope_tag, dtype=pl.String).alias(ROW_DEPARTMENT))
        filtered = _apply_policy_or_error(
            frame,
            policy_access,
            preserve_internal_columns=(ROW_DEPARTMENT,),
        )
        selected = [*file_fields, ROW_DEPARTMENT]
        can_combine = can_combine_op
        return _input(
            ctx,
            filtered.select(selected),
            file_fields,
            None,
            frozenset({scope_tag}),
            scope_kind="business_scope",
            combine_allowed=can_combine,
            cross_source_combine=can_combine,
            code_allowed=can_code,
            restricted=_policy_restricted(policy_access),
        )

    if derived_binding := definition.derived:
        if policy_access.uses_legacy_object_grants or policy_access.requires_department_domain:
            raise AppError(ErrorCode.PERMISSION_DENIED, "派生数据集须通过显式整表或业务键策略授权")
        derived_fields = file_fields_for_binding(derived_binding, policy_access=policy_access)
        if not derived_fields:
            raise AppError(ErrorCode.PERMISSION_DENIED, "当前账号在该派生数据集上没有可见字段")
        frame = await load_derived_dataset_frame(
            ctx,
            db,
            dataset=row,
            settings=settings,
            max_rows=_integer(ctx, ANALYSIS_SOURCE_MAX_ROWS_KEY),
            structure_only=structure_only,
        )
        scope_tag = f"scope:{row.id}"
        frame = frame.with_columns(pl.lit(scope_tag, dtype=pl.String).alias(ROW_DEPARTMENT))
        filtered = _apply_policy_or_error(
            frame,
            policy_access,
            preserve_internal_columns=(ROW_DEPARTMENT,),
        )
        selected = [*derived_fields, ROW_DEPARTMENT]
        can_combine = can_combine_op
        return _input(
            ctx,
            filtered.select(selected),
            derived_fields,
            None,
            frozenset({scope_tag}),
            scope_kind="business_scope",
            combine_allowed=can_combine,
            cross_source_combine=can_combine,
            code_allowed=can_code,
            restricted=_policy_restricted(policy_access),
        )

    builtin_fields = builtin_fields_for_kind(kind, policy_access=policy_access)
    if not builtin_fields:
        raise AppError(ErrorCode.PERMISSION_DENIED, "当前账号在该数据集上没有可见字段")

    if structure_only:
        schema = {k: pl.Float64 if v == "measure" else pl.String for k, v in BUILTIN_FIELDS[kind].items()}
        key = None if kind == "departments" else "person_key"
        dept_col = DEPARTMENT_KEY if key else ROW_DEPARTMENT
        if key:
            schema[key] = pl.String
            schema[DEPARTMENT_KEY] = pl.String
            schema[DEPARTMENT_MATCH] = pl.String
        else:
            schema[ROW_DEPARTMENT] = pl.String
        struct_frame = pl.DataFrame(schema=schema)
        if not policy_access.uses_legacy_object_grants:
            preserve = (key, DEPARTMENT_KEY, DEPARTMENT_MATCH) if key else (ROW_DEPARTMENT,)
            struct_frame = _apply_policy_or_error(
                struct_frame,
                policy_access,
                allowed_department_ids=frozenset(),
                department_id_column=dept_col,
                preserve_internal_columns=preserve,
            )
        selected = [*builtin_fields, *((key, DEPARTMENT_KEY, DEPARTMENT_MATCH) if key else (ROW_DEPARTMENT,))]
        can_combine = False if key else (True if policy_access.uses_legacy_object_grants else can_combine_op)
        can_cross = False if (key or policy_access.uses_legacy_object_grants) else can_combine_op
        return _input(
            ctx,
            struct_frame.select(selected),
            builtin_fields,
            key,
            frozenset(),
            scope_kind="department_domain",
            combine_allowed=can_combine,
            cross_source_combine=can_cross,
            code_allowed=can_code,
            restricted=True if key else _policy_restricted(policy_access),
        )

    permissions = (ANALYSIS_DATASET_READ, _READ[kind], *execution_permissions)
    if kind == "departments":
        stmt = sa.select(Department.name, sa.cast(Department.id, sa.String).label(ROW_DEPARTMENT)).where(
            scope_filter_all(ctx, permissions, domain_column=Department.id, owner_column=sa.null())
        )
    else:
        stmt = (
            sa.select(
                sa.cast(Employee.id, sa.String).label("person_key"),
                sa.cast(Department.id, sa.String).label(DEPARTMENT_KEY),
            )
            .join(Department, Employee.primary_department_id == Department.id)
            .where(
                Employee.employee_type == EmployeeType.MEMBER.value,
                scope_filter_all(
                    ctx, permissions, domain_column=Employee.primary_department_id, owner_column=Employee.id
                ),
                scope_filter_all(ctx, (ORG_DEPARTMENT_READ,), domain_column=Department.id, owner_column=sa.null()),
            )
        )
    cap = analysis_limits(ctx).source_max_rows
    result = await db.execute(stmt.limit(cap + 1))
    frame = pl.DataFrame(result.all(), schema=list(result.keys()), orient="row")
    if frame.height > cap:
        raise AppError(ErrorCode.ANALYSIS_LIMIT, "分析输入超过行数上限")
    if not frame.height:
        frame = frame.cast(
            {k: (pl.Float64 if BUILTIN_FIELDS[kind].get(k) == "measure" else pl.String) for k in frame.columns}
        )
    if kind == "employees":
        frame = await _with_department_labels(ctx, db, frame)
    person = kind == "employees"
    dept_col = DEPARTMENT_KEY if person else ROW_DEPARTMENT
    allowed = frozenset(frame[dept_col].unique().to_list())
    if not policy_access.uses_legacy_object_grants:
        if policy_access.allowed_department_ids is not None:
            allowed = allowed & policy_access.allowed_department_ids
        if policy_access.denied_department_ids:
            allowed = allowed - policy_access.denied_department_ids
        preserve = ("person_key", DEPARTMENT_KEY, DEPARTMENT_MATCH) if person else (ROW_DEPARTMENT,)
        frame = _apply_policy_or_error(
            frame,
            policy_access,
            allowed_department_ids=allowed,
            department_id_column=dept_col,
            preserve_internal_columns=preserve,
        )
        allowed = frozenset(frame[dept_col].unique().to_list())
    selected = [*builtin_fields, *(("person_key", DEPARTMENT_KEY, DEPARTMENT_MATCH) if person else (ROW_DEPARTMENT,))]
    can_combine = False if person else (True if policy_access.uses_legacy_object_grants else can_combine_op)
    can_cross = False if (person or policy_access.uses_legacy_object_grants) else can_combine_op
    return _input(
        ctx,
        frame.select(selected),
        builtin_fields,
        "person_key" if person else None,
        allowed,
        scope_kind="department_domain",
        combine_allowed=can_combine,
        cross_source_combine=can_cross,
        code_allowed=can_code,
        restricted=True if person else _policy_restricted(policy_access),
    )


# 画布定义含代码和协作者，不能作为通用助手工具注册。分析场景仅可使用结构化操作。
CANVAS_OBJECT = ObjectGrantObjectType.ANALYSIS_CANVAS


def require_permission(ctx: TenantContext, permission: str) -> None:
    if not has_permission(ctx, permission):
        raise AppError(ErrorCode.PERMISSION_DENIED, "缺少分析操作权限")


def _project_canvas_access(ctx: TenantContext, row: AnalysisCanvas, proj: ProjectAccessResult) -> AssetCapabilities:
    if not proj.can_read:
        return DENIED_ASSET_CAPABILITIES
    is_creator = not ctx.is_support_session and ctx.employee_id == row.created_by
    has_manage = has_permission(ctx, ANALYSIS_CANVAS_MANAGE)
    # 项目角色为项目内资产硬上限：降级为 viewer 或项目归档后不得借原创建者或旧协作者权限继续编辑。
    is_owner = proj.can_manage_members or (proj.can_create_assets and is_creator)
    can_edit = proj.can_edit_assets or (proj.can_create_assets and is_creator)
    return AssetCapabilities(
        can_view=True,
        can_interact=True,
        can_run=proj.can_run,
        can_edit=can_edit,
        can_export=proj.can_run,
        can_reshare=is_owner and has_manage and not proj.archived,
        is_owner=is_owner,
        via_manage_permission=False,
        via_project_role=True,
        via_internal_share=False,
    )


def _standalone_canvas_base_access(ctx: TenantContext, row: AnalysisCanvas) -> AssetCapabilities:
    if ctx.is_support_session:
        return DENIED_ASSET_CAPABILITIES
    if ctx.employee_id == row.created_by:
        has_manage = has_permission(ctx, ANALYSIS_CANVAS_MANAGE)
        return AssetCapabilities(
            can_view=True,
            can_interact=True,
            can_run=True,
            can_edit=True,
            can_export=True,
            can_reshare=has_manage,
            is_owner=True,
            via_manage_permission=False,
            via_project_role=False,
            via_internal_share=False,
        )
    return DENIED_ASSET_CAPABILITIES


async def canvas_access(ctx: TenantContext, db: AsyncSession, row: AnalysisCanvas) -> AssetCapabilities:
    res = await canvases_access_batch(ctx, db, (row,))
    return res[row.id]


async def canvases_access_batch(
    ctx: TenantContext,
    db: AsyncSession,
    rows: Sequence[AnalysisCanvas],
    *,
    department_sets: tuple[set[UUID], set[UUID]] | None = None,
    prefetched_projects: Mapping[UUID, ProjectAccessResult] | None = None,
    memberships: SubjectMemberships | None = None,
) -> dict[UUID, AssetCapabilities]:
    """批量判定画布细粒度访问能力（归属 / 项目角色 / 细粒度内部分享），消除列表 N+1 查询并与 canvas_access 完全等价。"""
    if not rows:
        return {}
    if ctx.is_support_session:
        return {row.id: DENIED_ASSET_CAPABILITIES for row in rows}

    dept_sets = (
        department_sets
        if department_sets is not None
        else (
            (set(memberships.direct_depts), set(memberships.ancestor_depts))
            if memberships is not None
            else await load_employee_department_sets(db, employee_id=ctx.employee_id)
        )
    )
    subject = (
        memberships
        if memberships is not None
        else await load_subject_memberships(db, ctx=ctx, department_sets=dept_sets)
    )
    proj_map: dict[UUID, ProjectAccessResult] = dict(prefetched_projects or {})
    missing_project_ids = [
        row.project_id for row in rows if row.project_id is not None and row.project_id not in proj_map
    ]
    if missing_project_ids:
        proj_map.update(
            await evaluate_projects_access(db, ctx=ctx, project_ids=missing_project_ids, department_sets=dept_sets)
        )

    need_share_ids: list[UUID] = []
    base_by_id: dict[UUID, AssetCapabilities] = {}
    archived_by_id: dict[UUID, bool] = {}
    for row in rows:
        if row.project_id is not None:
            proj = proj_map.get(row.project_id)
            archived_by_id[row.id] = bool(proj.archived) if proj is not None else False
            base = _project_canvas_access(ctx, row, proj) if proj is not None else DENIED_ASSET_CAPABILITIES
        else:
            archived_by_id[row.id] = False
            base = _standalone_canvas_base_access(ctx, row)
        base_by_id[row.id] = base
        # 项目成员受项目角色硬上限约束，无需叠加内部分享；仅非项目成员或尚未拥有全量能力的独立画布查内部分享表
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
            asset_type=AnalysisShareAssetType.CANVAS,
            asset_ids=need_share_ids,
            memberships=subject,
        )
        if need_share_ids
        else {}
    )

    has_manage = has_permission(ctx, ANALYSIS_CANVAS_MANAGE)
    results: dict[UUID, AssetCapabilities] = {}
    for row in rows:
        base = base_by_id[row.id]
        shared = shared_map.get(row.id, DENIED_ASSET_CAPABILITIES)
        merged = merge_capabilities(base, shared, project_archived=archived_by_id[row.id])
        clamp_edit = merged.can_edit and not has_manage and not merged.is_owner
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


async def authorized_canvas_dependencies_batch(
    ctx: TenantContext,
    db: AsyncSession,
    canvas_deps: Sequence[tuple[UUID, set[UUID], UUID | None]],
    *,
    department_sets: tuple[set[UUID], set[UUID]] | None = None,
    required_operation: str = "read",
) -> set[UUID]:
    """批量校验画布依赖数据集的可见授权，返回所有依赖均已授权的画布编号集合。"""
    if not canvas_deps:
        return set()
    authorized: set[UUID] = set()
    pending: list[tuple[UUID, set[UUID], UUID | None]] = []
    all_dataset_ids: set[UUID] = set()
    can_read_datasets = has_permission(ctx, ANALYSIS_DATASET_READ)
    for canvas_id, ds_ids, project_id in canvas_deps:
        if not ds_ids:
            authorized.add(canvas_id)
        elif can_read_datasets:
            pending.append((canvas_id, ds_ids, project_id))
            all_dataset_ids.update(ds_ids)

    if not pending:
        return authorized

    datasets_by_id = {
        row.id: row
        for row in (await db.scalars(sa.select(AnalysisDataset).where(AnalysisDataset.id.in_(all_dataset_ids)))).all()
    }
    if not datasets_by_id:
        return authorized

    policies_by_id = await load_dataset_policies_map(db, dataset_ids=list(datasets_by_id))
    direct_depts, ancestor_depts = (
        (set(), set())
        if ctx.is_support_session
        else (
            department_sets
            if department_sets is not None
            else await load_employee_department_sets(db, employee_id=ctx.employee_id)
        )
    )

    definitions: dict[UUID, DatasetDefinition] = {}
    all_cols_map: dict[UUID, list[str]] = {}
    invalid_dataset_ids: set[UUID] = set()
    for ds_id, ds in datasets_by_id.items():
        try:
            definition = DatasetDefinition.model_validate(ds.definition)
        except ValidationError:
            # BL-044：批量校验单条数据集定义损坏时仅隔离该数据集（Fail-Closed），不拖垮同租户其余健康画布列表。
            logging.getLogger(__name__).warning(
                "analysis.batch_dataset_definition_invalid dataset_id=%s",
                ds_id,
            )
            invalid_dataset_ids.add(ds_id)
            continue
        definitions[ds_id] = definition
        all_cols_map[ds_id] = all_columns_for_definition(definition)

    policy_results: dict[tuple[UUID, UUID | None], EffectiveDatasetAccess] = {}
    legacy_candidate_ids: set[UUID] = set()
    for _, ds_ids, project_id in pending:
        for ds_id in ds_ids:
            pair = (ds_id, project_id)
            if pair in policy_results or ds_id not in datasets_by_id or ds_id in invalid_dataset_ids:
                continue
            ds = datasets_by_id[ds_id]
            pa = evaluate_policies_in_memory(
                dataset_project_id=ds.project_id,
                scope_migration_status=ds.scope_migration_status,
                policies=() if ctx.is_support_session else policies_by_id.get(ds_id, ()),
                employee_id=ctx.employee_id,
                direct_depts=direct_depts,
                ancestor_depts=ancestor_depts,
                target_project_id=project_id,
                required_operation=required_operation,
                all_columns=all_cols_map[ds_id],
                is_support_session=ctx.is_support_session,
            )
            policy_results[pair] = pa
            if pa.allowed and pa.uses_legacy_object_grants:
                legacy_candidate_ids.add(ds_id)

    legacy_access = (
        await check_objects_access(
            db,
            ctx=ctx,
            object_type=DATASET_OBJECT,
            objects=[(ds_id, datasets_by_id[ds_id].owner_employee_id) for ds_id in legacy_candidate_ids],
            manage_permission=ANALYSIS_DATASET_MANAGE,
            department_sets=(direct_depts, ancestor_depts),
        )
        if legacy_candidate_ids
        else {}
    )

    pair_authorized: dict[tuple[UUID, UUID | None], bool] = {}
    for pair, pa in policy_results.items():
        ds_id = pair[0]
        if not pa.allowed:
            pair_authorized[pair] = False
            continue
        if pa.uses_legacy_object_grants and not legacy_access[ds_id].can_read:
            pair_authorized[pair] = False
            continue
        definition = definitions[ds_id]
        if not readable(ctx, definition, policy_access=pa):
            pair_authorized[pair] = False
            continue
        pair_authorized[pair] = bool(visible_fields_for_definition(definition, policy_access=pa))

    for canvas_id, ds_ids, project_id in pending:
        if all(pair_authorized.get((ds_id, project_id), False) for ds_id in ds_ids):
            authorized.add(canvas_id)
    return authorized


async def authorized_dependencies(
    ctx: TenantContext,
    db: AsyncSession,
    ids: set[UUID],
    *,
    lock: bool = False,
    project_id: UUID | None = None,
    required_operation: str = "read",
) -> dict[UUID, bool] | None:
    """全部授权后返回逐源涉人标记（空集合返回空字典，任一未授权返回 None）。读依赖共享锁，数据集改删仍取排他锁。"""
    if not ids:
        return {}
    if lock:
        await db.execute(
            sa.select(AnalysisDataset.id)
            .where(AnalysisDataset.id.in_(ids))
            .order_by(AnalysisDataset.id)
            .with_for_update(read=True)
        )
    personal = {}
    for identifier in sorted(ids):
        definition = await authorized_dependency(
            ctx, db, identifier, project_id=project_id, required_operation=required_operation
        )
        if definition is None:
            return None
        personal[identifier] = (
            definition.external.person_related if definition.external else definition.kind == "employees"
        )
    return personal


def subflow_contains_python(node: SubflowNode) -> bool:
    """递归检查子流程节点内部是否嵌入未单独签章的 Python 代码步骤。"""
    stack: list[object] = list(node.config.steps)
    while stack:
        raw = stack.pop()
        if not isinstance(raw, dict):
            continue
        node_type = raw.get("type")
        if node_type == "python":
            return True
        if node_type == "subflow":
            cfg = raw.get("config")
            if isinstance(cfg, dict) and isinstance(cfg.get("steps"), list):
                stack.extend(cfg["steps"])
    return False


def code_contributing_sources(graph: PlanGraph) -> set[UUID]:
    """回溯计算流向任一 SQL/Python 代码节点（含内部包含代码步骤的子流程）的全部上游数据集编号。"""
    nodes_by_id = {node.id: node for node in graph.order}
    todo = [
        node.id
        for node in graph.order
        if isinstance(node, SqlNode | PythonNode) or (isinstance(node, SubflowNode) and _subflow_has_code_node(node))
    ]
    visited: set[str] = set(todo)
    dataset_ids: set[UUID] = set()
    while todo:
        current_id = todo.pop()
        for edge in graph.inputs.get(current_id, ()):
            src_id = edge.source
            if src_id in visited:
                continue
            visited.add(src_id)
            src_node = nodes_by_id.get(src_id)
            if isinstance(src_node, DatasetNode):
                dataset_ids.add(src_node.source_id)
            todo.append(src_id)
    return dataset_ids


def combine_contributing_sources(graph: PlanGraph) -> set[UUID]:
    """计算参与跨来源组合（Join/Union 来源数 > 1）或组织匹配（OrgMatchNode）左侧的全部上游数据集编号。"""
    node_sources: dict[str, set[UUID]] = {}
    node_datasets: dict[str, set[UUID]] = {}
    combine_dataset_ids: set[UUID] = set()
    for node in graph.order:
        if isinstance(node, DatasetNode):
            node_sources[node.id] = {node.source_id}
            node_datasets[node.id] = {node.config.dataset_id}
        elif isinstance(node, ExcelNode):
            node_sources[node.id] = {node.source_id}
            node_datasets[node.id] = set()
        else:
            srcs: set[UUID] = set()
            ds_ids: set[UUID] = set()
            for edge in graph.inputs.get(node.id, ()):
                srcs.update(node_sources.get(edge.source, ()))
                ds_ids.update(node_datasets.get(edge.source, ()))
            node_sources[node.id] = srcs
            node_datasets[node.id] = ds_ids
            if (isinstance(node, JoinNode | UnionNode) and len(srcs) > 1) or isinstance(node, OrgMatchNode):
                combine_dataset_ids.update(ds_ids)
    return combine_dataset_ids


async def authorized_sources(
    ctx: TenantContext,
    db: AsyncSession,
    graph: PlanGraph,
    box: SecretBox,
    settings: Settings,
    *,
    request: dto.Run | None = None,
    clock: UtcClock = utc_now,
    project_id: UUID | None = None,
    policy_overrides: Mapping[UUID, EffectiveDatasetAccess] | None = None,
) -> dict[UUID, View]:
    # 授权始终核对全图，实际读取按执行范围去重。自由本地表格走独立本地域，不触发真实外表取数。
    permissions = (ANALYSIS_CANVAS_READ, ANALYSIS_CANVAS_EXECUTE) if request else (ANALYSIS_CANVAS_READ,)
    required = {node.id for node in graph.order if isinstance(node, ExcelNode)}
    if request and request.excel_inputs.keys() != required:
        raise AppError(ErrorCode.VALIDATION_FAILED, "请仅为本次运行所需的 Excel 节点选择文件")
    if request and sum(map(len, request.excel_inputs.values())) > 16 * 1024**2:
        raise AppError(ErrorCode.ANALYSIS_LIMIT, "本次 Excel 输入总量过大，请减少文件或行数")
    code_sources = code_contributing_sources(graph)
    combine_sources = combine_contributing_sources(graph)
    views: dict[UUID, View] = {}
    for node in graph.order:
        if isinstance(node, DatasetNode) and node.source_id not in views:
            views[node.source_id], _ = await _load(
                ctx,
                db,
                node.source_id,
                box,
                settings,
                permissions,
                structure_only=request is None,
                project_id=project_id,
                policy_override=(policy_overrides or {}).get(node.source_id),
                require_code_operation=node.source_id in code_sources,
                require_combine_operation=node.source_id in combine_sources,
            )
        elif isinstance(node, ExcelNode):
            fields: dict[str, Classification] = dict(node.config.columns)
            frame = excel.structure(fields)
            if request:
                binding = excel.Binding(request.run_id, node.id, excel.schema_digest(fields))
                frame = excel.consume(
                    ctx, binding, request.excel_inputs[node.id], fields, analysis_limits(ctx), box, clock
                )
            measures = frozenset(k for k, kind in fields.items() if kind == "measure")
            dimensions = tuple(k for k, kind in fields.items() if kind == "dimension")
            views[node.source_id] = View(
                "dataset",
                frame,
                measures,
                dimensions,
                None,
                LOCAL_EXCEL_DOMAIN,
                ROW_DEPARTMENT,
                frozenset({LOCAL_EXCEL_DEPARTMENT}),
                scope_kind="local_excel",
                combine_allowed=True,
                cross_source_combine=True,
                code_allowed=True,
                restricted=False,
            )
    return views


async def _run_cancel_aware[T](
    tracker: runs.RunTracker | None,
    fn: Callable[[], T],
    *,
    cancel_event: threading.Event,
) -> T:
    """将父进程阻塞磁盘/游标准备步骤放入工作线程，并每 80ms 探测实时取消标记或协程取消。"""
    if cancel_event.is_set():
        raise Cancelled
    if tracker is None:
        return await asyncio.to_thread(fn)
    if await tracker.is_cancel_requested_live():
        cancel_event.set()
        raise Cancelled
    task = asyncio.create_task(asyncio.to_thread(fn))
    try:
        while not task.done():
            await asyncio.wait([task], timeout=0.08)
            if not task.done() and await tracker.is_cancel_requested_live():
                cancel_event.set()
                raise Cancelled
        return task.result()
    finally:
        if not task.done():
            cancel_event.set()
            await asyncio.gather(task, return_exceptions=True)


_STAGING_BATCH_ROWS = 65_536


def _destroy_raw_stage_dir_strict(raw_stage_dir: Path) -> None:
    """严格物理销毁未裁剪外部原始分片目录；删除失败或仍有残留时立刻阻断交接，禁止继续启动子进程。"""
    try:
        if raw_stage_dir.exists():
            shutil.rmtree(raw_stage_dir, ignore_errors=False)
        if raw_stage_dir.exists():
            raise OSError("未裁剪外部原始分片目录删除后仍存在")
    except OSError as exc:
        raise AppError(
            ErrorCode.INTERNAL_ERROR,
            "无法清理外部数据源未裁剪原始分片，已阻断分析执行",
        ) from exc


def _view_to_staged_source(
    source_id: UUID,
    view: View,
    *,
    staged_paths: tuple[Path, ...],
    schema: dict[str, pl.DataType],
    row_count: int | None = None,
) -> StagedSource:
    return StagedSource(
        source_id=source_id,
        name=view.name,
        format="parquet",
        paths=staged_paths,
        schema=schema,
        measures=view.measures,
        dimensions=view.dimensions,
        scope_kind=view.scope_kind,
        department_domain=view.department_domain,
        department_identity=view.department_identity,
        authorized_departments=view.authorized_departments,
        combine_allowed=view.combine_allowed,
        cross_source_combine=view.cross_source_combine,
        code_allowed=view.code_allowed,
        restricted=view.restricted,
        person_key=None,
        row_count=row_count,
    )


async def load_authorized_sources_auto(
    ctx: TenantContext,
    db: AsyncSession,
    graph: PlanGraph,
    box: SecretBox,
    settings: Settings,
    *,
    request: dto.Run | None = None,
    clock: UtcClock = utc_now,
    project_id: UUID | None = None,
    policy_overrides: Mapping[UUID, EffectiveDatasetAccess] | None = None,
    tracker: runs.RunTracker | None = None,
    allow_out_of_core: bool = True,
) -> tuple[dict[UUID, View], dict[UUID, StagedSource] | None, OutOfCoreWorkspace | None]:
    """按图拓扑与数据规模单趟自适应加载授权输入：

    - 涉人数据、临时 Excel、结构推导或含不支持外存节点时，严禁落盘，直接走既有内存通道；
    - 全部为受控外存算子且任一持久化来源超过 out_of_core_threshold_rows 时，父进程流式授权裁剪后写入
      独占 OutOfCoreWorkspace.inputs/ 交由 plan_ooc 隔离进程执行，外部只读 PG 原始未裁剪分片在裁剪后立即物理销毁；
    - 全过程支持实时取消探测、溢盘容量控制与异常归零清理。
    """
    if request is None or not allow_out_of_core or not plan_supports_out_of_core(graph):
        views = await authorized_sources(
            ctx,
            db,
            graph,
            box,
            settings,
            request=request,
            clock=clock,
            project_id=project_id,
            policy_overrides=policy_overrides,
        )
        return views, None, None

    if request.excel_inputs:
        raise AppError(ErrorCode.VALIDATION_FAILED, "请仅为本次运行所需的 Excel 节点选择文件")

    permissions = (ANALYSIS_CANVAS_READ, ANALYSIS_CANVAS_EXECUTE)
    limits = analysis_limits(ctx)
    threshold = limits.out_of_core_threshold_rows
    max_source_rows = limits.source_max_rows
    ooc_max_temp_bytes = limits.spill_max_mb * 1024 * 1024
    code_sources = code_contributing_sources(graph)
    combine_sources = combine_contributing_sources(graph)

    cancel_event = threading.Event()

    def _check_cancelled() -> None:
        if cancel_event.is_set():
            raise Cancelled

    async def _run_sync[T](fn: Callable[[], T]) -> T:
        return await _run_cancel_aware(tracker, fn, cancel_event=cancel_event)

    views: dict[UUID, View] = {}
    staged_sources: dict[UUID, StagedSource] = {}
    workspace: OutOfCoreWorkspace | None = None
    raw_temp_dirs: list[Path] = []

    async def _stage_memory_view(ws: OutOfCoreWorkspace, source_id: UUID, mem_view: View) -> None:
        if mem_view.person_key is not None or mem_view.scope_kind == "local_excel":
            raise OutOfCoreError("invalid_source", "涉人或临时本地表格禁止进入外存工作空间")
        staged_path = ws.allocate_input_dir(f"ds_{source_id.hex}") / "data.parquet"

        def _write() -> dict[str, pl.DataType]:
            _check_cancelled()
            mem_view.frame.write_parquet(staged_path, compression="zstd")
            return dict(mem_view.frame.schema)

        schema = await _run_sync(_write)
        ws.assert_disk_budget()
        staged_sources[source_id] = _view_to_staged_source(
            source_id,
            mem_view,
            staged_paths=(staged_path,),
            schema=schema,
            row_count=mem_view.frame.height,
        )
        views[source_id] = _dc_replace(mem_view, frame=mem_view.frame.clear())

    async def _ensure_workspace() -> OutOfCoreWorkspace:
        nonlocal workspace
        if workspace is not None:
            return workspace
        cfg = OutOfCoreConfig(
            memory_mb=limits.memory_mb,
            threads=limits.threads,
            max_temp_mb=limits.spill_max_mb,
            timeout_seconds=float(limits.timeout_seconds),
            max_source_rows=limits.source_max_rows,
            max_output_rows=limits.max_rows,
        )
        ws = OutOfCoreWorkspace(cfg, job_id=request.run_id.hex[:12])
        ws.__enter__()
        workspace = ws
        # 若同画布内已有小表先读入内存，晋升写入独占 inputs/，统一走 plan_ooc 隔离进程
        for prev_id, prev_view in list(views.items()):
            if prev_id not in staged_sources:
                await _stage_memory_view(ws, prev_id, prev_view)
        return ws

    async def _sink_lazy_to_workspace(
        ws: OutOfCoreWorkspace,
        source_id: UUID,
        lazy: pl.LazyFrame,
        *,
        fields: dict[str, Classification],
        allowed: frozenset[str],
        scope_kind: ScopeKind,
        combine_allowed: bool,
        cross_source_combine: bool,
        code_allowed: bool,
        restricted: bool,
        raw_parts_to_unlink: Sequence[Path] = (),
        raw_part_transform: Callable[[pl.LazyFrame], pl.LazyFrame] | None = None,
    ) -> None:
        """可中止分批写出裁剪后 Parquet 分片，并在每一批执行过程容量上限检查与实时取消检查。"""
        input_dir = ws.allocate_input_dir(f"ds_{source_id.hex}")

        def _sink_batched() -> tuple[tuple[Path, ...], dict[str, pl.DataType], int]:
            written: list[Path] = []
            part_idx = 0
            total_written = 0
            resolved_schema = dict(lazy.collect_schema())

            def _emit_batch(batch_df: pl.DataFrame) -> None:
                nonlocal part_idx, total_written
                _check_cancelled()
                if batch_df.is_empty():
                    return
                part_path = input_dir / f"part_{part_idx:06d}.parquet"
                batch_df.write_parquet(part_path, compression="zstd")
                written.append(part_path)
                part_idx += 1
                total_written += batch_df.height
                ws.assert_disk_budget()
                _check_cancelled()

            if raw_parts_to_unlink and raw_part_transform is not None:
                for raw_part in raw_parts_to_unlink:
                    _check_cancelled()
                    part_lf = raw_part_transform(pl.scan_parquet(raw_part))
                    for batch_df in part_lf.collect_batches(chunk_size=_STAGING_BATCH_ROWS, engine="streaming"):
                        _emit_batch(batch_df)
                    # 逐片裁剪落盘后立即物理删除已消费原始分片（不吞错，失败立刻阻断交接）
                    try:
                        raw_part.unlink()
                    except OSError as exc:
                        raise AppError(
                            ErrorCode.INTERNAL_ERROR,
                            "无法清理外部数据源未裁剪原始分片，已阻断分析执行",
                        ) from exc
            else:
                for batch_df in lazy.collect_batches(chunk_size=_STAGING_BATCH_ROWS, engine="streaming"):
                    _emit_batch(batch_df)

            if not written:
                _check_cancelled()
                empty_path = input_dir / "part_000000.parquet"
                pl.DataFrame(schema=resolved_schema).write_parquet(empty_path, compression="zstd")
                written.append(empty_path)
                ws.assert_disk_budget()

            final_schema = dict(pl.scan_parquet(written[0]).collect_schema())
            return tuple(written), final_schema, total_written

        staged_paths, staged_schema, staged_rows = await _run_sync(_sink_batched)
        ws.assert_disk_budget()
        empty_frame = pl.DataFrame(schema=staged_schema)
        empty_view, _ = _input(
            ctx,
            empty_frame,
            fields,
            None,
            allowed,
            scope_kind=scope_kind,
            combine_allowed=combine_allowed,
            cross_source_combine=cross_source_combine,
            code_allowed=code_allowed,
            restricted=restricted,
        )
        views[source_id] = empty_view
        staged_sources[source_id] = _view_to_staged_source(
            source_id,
            empty_view,
            staged_paths=staged_paths,
            schema=staged_schema,
            row_count=staged_rows,
        )

    try:
        for node in graph.order:
            if not isinstance(node, DatasetNode) or node.source_id in views:
                continue
            if tracker is not None and await tracker.is_cancel_requested_live():
                cancel_event.set()
                raise Cancelled

            row, definition, policy_access, can_code, can_combine_op, is_person_source = await _authorize_dataset(
                ctx,
                db,
                node.source_id,
                structure_only=False,
                project_id=project_id,
                policy_override=(policy_overrides or {}).get(node.source_id),
                require_code_operation=node.source_id in code_sources,
                require_combine_operation=node.source_id in combine_sources,
            )
            if is_person_source:
                # 纵深防御：涉人数据严禁落盘，回退既有内存通道
                if workspace is not None:
                    workspace.cleanup()
                    workspace = None
                fallback_views = await authorized_sources(
                    ctx,
                    db,
                    graph,
                    box,
                    settings,
                    request=request,
                    clock=clock,
                    project_id=project_id,
                    policy_overrides=policy_overrides,
                )
                return fallback_views, None, None

            if file_binding := definition.file:
                if policy_access.uses_legacy_object_grants or policy_access.requires_department_domain:
                    raise AppError(ErrorCode.PERMISSION_DENIED, "文件数据集须通过显式整表或业务键策略授权")
                file_fields = file_fields_for_binding(file_binding, policy_access=policy_access)
                if not file_fields:
                    raise AppError(ErrorCode.PERMISSION_DENIED, "当前账号在该数据集上没有可见字段")
                paths, canonical_schema, total_rows = await resolve_file_dataset_parquet_sources(
                    ctx,
                    db,
                    dataset_id=row.id,
                    binding=file_binding,
                    settings=settings,
                    max_rows=max_source_rows,
                    check_cancelled=_check_cancelled,
                    run_sync=_run_sync,
                )
                canonical_cols = list(file_binding.columns)
                scans = [pl.scan_parquet(p).select(canonical_cols).cast(canonical_schema) for p in paths]
                lf = pl.concat(scans, how="vertical") if len(scans) > 1 else scans[0]
                scope_tag = f"scope:{row.id}"
                lf = lf.with_columns(pl.lit(scope_tag, dtype=pl.String).alias(ROW_DEPARTMENT))
                lf = _apply_policy_lazy_or_error(
                    lf,
                    policy_access,
                    preserve_internal_columns=(ROW_DEPARTMENT,),
                ).select([*file_fields, ROW_DEPARTMENT])

                if workspace is not None or total_rows > threshold:
                    ws = await _ensure_workspace()
                    await _sink_lazy_to_workspace(
                        ws,
                        row.id,
                        lf,
                        fields=file_fields,
                        allowed=frozenset({scope_tag}),
                        scope_kind="business_scope",
                        combine_allowed=can_combine_op,
                        cross_source_combine=can_combine_op,
                        code_allowed=can_code,
                        restricted=_policy_restricted(policy_access),
                    )
                else:
                    frame = await _run_sync(lambda target_lf=lf: target_lf.collect(engine="streaming"))
                    views[row.id], _ = _input(
                        ctx,
                        frame,
                        file_fields,
                        None,
                        frozenset({scope_tag}),
                        scope_kind="business_scope",
                        combine_allowed=can_combine_op,
                        cross_source_combine=can_combine_op,
                        code_allowed=can_code,
                        restricted=_policy_restricted(policy_access),
                    )
                continue

            if derived_binding := definition.derived:
                if policy_access.uses_legacy_object_grants or policy_access.requires_department_domain:
                    raise AppError(ErrorCode.PERMISSION_DENIED, "派生数据集须通过显式整表或业务键策略授权")
                derived_fields = file_fields_for_binding(derived_binding, policy_access=policy_access)
                if not derived_fields:
                    raise AppError(ErrorCode.PERMISSION_DENIED, "当前账号在该派生数据集上没有可见字段")
                d_path, selected_schema, total_rows = await resolve_derived_dataset_parquet_source(
                    ctx,
                    db,
                    dataset=row,
                    settings=settings,
                    max_rows=max_source_rows,
                    check_cancelled=_check_cancelled,
                    run_sync=_run_sync,
                )
                lf = pl.scan_parquet(d_path).select(list(selected_schema.names()))
                scope_tag = f"scope:{row.id}"
                lf = lf.with_columns(pl.lit(scope_tag, dtype=pl.String).alias(ROW_DEPARTMENT))
                lf = _apply_policy_lazy_or_error(
                    lf,
                    policy_access,
                    preserve_internal_columns=(ROW_DEPARTMENT,),
                ).select([*derived_fields, ROW_DEPARTMENT])

                if workspace is not None or total_rows > threshold:
                    ws = await _ensure_workspace()
                    await _sink_lazy_to_workspace(
                        ws,
                        row.id,
                        lf,
                        fields=derived_fields,
                        allowed=frozenset({scope_tag}),
                        scope_kind="business_scope",
                        combine_allowed=can_combine_op,
                        cross_source_combine=can_combine_op,
                        code_allowed=can_code,
                        restricted=_policy_restricted(policy_access),
                    )
                else:
                    frame = await _run_sync(lambda target_lf=lf: target_lf.collect(engine="streaming"))
                    views[row.id], _ = _input(
                        ctx,
                        frame,
                        derived_fields,
                        None,
                        frozenset({scope_tag}),
                        scope_kind="business_scope",
                        combine_allowed=can_combine_op,
                        cross_source_combine=can_combine_op,
                        code_allowed=can_code,
                        restricted=_policy_restricted(policy_access),
                    )
                continue

            if binding := definition.external:
                external_fields = external_fields_for_binding(binding, policy_access=policy_access)
                if not external_fields:
                    raise AppError(ErrorCode.PERMISSION_DENIED, "当前账号在该数据集上没有可见字段")
                dept = binding.department_id_column
                extra_scope_cols: list[str] = []
                if not policy_access.uses_legacy_object_grants:
                    grant_groups = tuple(
                        g.row_scope_group for g in policy_access.policy_grants if g.row_scope_group is not None
                    )
                    for grp in (*policy_access.allowed_row_groups, *policy_access.denied_row_groups, *grant_groups):
                        for flt in grp.filters:
                            if (
                                flt.column not in binding.columns
                                and flt.column != dept
                                and flt.column not in extra_scope_cols
                            ):
                                extra_scope_cols.append(flt.column)

                raw_stage_dir: Path | None = None

                def _create_raw_stage_dir() -> Path:
                    nonlocal raw_stage_dir
                    created = Path(tempfile.mkdtemp(prefix=f"zghmvp-pgraw-{request.run_id.hex[:8]}-")).resolve()
                    os.chmod(created, 0o700)
                    raw_stage_dir = created
                    raw_temp_dirs.append(created)
                    return created

                try:
                    adaptive = await extract_analysis_columns_adaptive(
                        db,
                        tenant_id=ctx.tenant_id,
                        source_id=binding.source_id,
                        secret_box=box,
                        settings=settings,
                        table=binding.table,
                        columns=[*binding.columns, *(k for k in (dept,) if k), *extra_scope_cols],
                        timeout=int(limits.timeout_seconds),
                        max_rows=max_source_rows,
                        spill_threshold_rows=0 if workspace is not None else threshold,
                        output_dir_factory=_create_raw_stage_dir,
                        max_bytes=ooc_max_temp_bytes,
                        check_cancelled=_check_cancelled,
                        run_sync=_run_sync,
                    )
                    for col, col_kind in binding.columns.items():
                        if col_kind == "measure" and not adaptive.schema[col].is_numeric():
                            raise AppError(ErrorCode.VALIDATION_FAILED, "度量必须为数值列")

                    is_business_scope = (
                        not policy_access.uses_legacy_object_grants
                        and policy_access.row_scope_mode
                        in {DatasetRowScopeMode.ALL_ROWS, DatasetRowScopeMode.BUSINESS_KEY}
                    )
                    if not is_business_scope and not dept:
                        raise AppError(ErrorCode.VALIDATION_FAILED, "缺少部门映射或显式业务范围策略")

                    if adaptive.streamed is None:
                        assert adaptive.frame is not None
                        mem_frame = adaptive.frame
                        if is_business_scope:
                            filtered = _apply_policy_or_error(
                                mem_frame,
                                policy_access,
                                department_id_column=dept,
                                preserve_internal_columns=(ROW_DEPARTMENT,),
                            )
                            scope_tag = f"scope:{row.id}"
                            tagged = filtered.with_columns(pl.lit(scope_tag, dtype=pl.String).alias(ROW_DEPARTMENT))
                            views[row.id], _ = _input(
                                ctx,
                                tagged.select([*external_fields, ROW_DEPARTMENT]),
                                external_fields,
                                None,
                                frozenset({scope_tag}),
                                scope_kind="business_scope",
                                combine_allowed=can_combine_op,
                                cross_source_combine=can_combine_op,
                                code_allowed=can_code,
                                restricted=_policy_restricted(policy_access),
                            )
                        else:
                            assert dept is not None
                            departments_q = sa.select(sa.cast(Department.id, sa.String))
                            _validate_keys(mem_frame, dept, [str(n) for n in await db.scalars(departments_q)])
                            visible_q = departments_q.where(
                                scope_filter_all(
                                    ctx,
                                    (ANALYSIS_DATASET_READ, ORG_DEPARTMENT_READ, *permissions),
                                    domain_column=Department.id,
                                    owner_column=sa.null(),
                                )
                            )
                            allowed = frozenset(str(key) for key in await db.scalars(visible_q))
                            if not policy_access.uses_legacy_object_grants:
                                if policy_access.allowed_department_ids is not None:
                                    allowed = allowed & policy_access.allowed_department_ids
                                if policy_access.denied_department_ids:
                                    allowed = allowed - policy_access.denied_department_ids
                                filtered = _apply_policy_or_error(
                                    mem_frame,
                                    policy_access,
                                    allowed_department_ids=allowed,
                                    department_id_column=dept,
                                    preserve_internal_columns=(dept,),
                                )
                                dept_expr = pl.col(dept).cast(pl.String)
                                tagged = filtered.with_columns(dept_expr.alias(ROW_DEPARTMENT))
                            else:
                                dept_expr = pl.col(dept).cast(pl.String)
                                tagged = (
                                    mem_frame.lazy()
                                    .filter(dept_expr.is_in(list(allowed)))
                                    .with_columns(dept_expr.alias(ROW_DEPARTMENT))
                                    .collect()
                                )
                            can_combine = True if policy_access.uses_legacy_object_grants else can_combine_op
                            can_cross = False if policy_access.uses_legacy_object_grants else can_combine_op
                            views[row.id], _ = _input(
                                ctx,
                                tagged.select([*external_fields, ROW_DEPARTMENT]),
                                external_fields,
                                None,
                                allowed,
                                scope_kind="department_domain",
                                combine_allowed=can_combine,
                                cross_source_combine=can_cross,
                                code_allowed=can_code,
                                restricted=_policy_restricted(policy_access),
                            )
                    else:
                        # 超过外存阈值：父进程分批扫描私有原始分片 -> 校验与策略裁剪 -> 落盘至独占 workspace/inputs/
                        ws = await _ensure_workspace()
                        raw_parts = adaptive.streamed.parquet_paths
                        raw_lf = pl.scan_parquet(list(raw_parts))
                        if is_business_scope:
                            scope_tag = f"scope:{row.id}"

                            def _transform_biz(
                                part_lf: pl.LazyFrame,
                                *,
                                pa: EffectiveDatasetAccess = policy_access,
                                d_col: str | None = dept,
                                tag: str = scope_tag,
                                cols: tuple[str, ...] = (*external_fields, ROW_DEPARTMENT),
                            ) -> pl.LazyFrame:
                                return (
                                    _apply_policy_lazy_or_error(
                                        part_lf,
                                        pa,
                                        department_id_column=d_col,
                                        preserve_internal_columns=(ROW_DEPARTMENT,),
                                    )
                                    .with_columns(pl.lit(tag, dtype=pl.String).alias(ROW_DEPARTMENT))
                                    .select(list(cols))
                                )

                            cropped_lf = _transform_biz(raw_lf)
                            await _sink_lazy_to_workspace(
                                ws,
                                row.id,
                                cropped_lf,
                                fields=external_fields,
                                allowed=frozenset({scope_tag}),
                                scope_kind="business_scope",
                                combine_allowed=can_combine_op,
                                cross_source_combine=can_combine_op,
                                code_allowed=can_code,
                                restricted=_policy_restricted(policy_access),
                                raw_parts_to_unlink=raw_parts,
                                raw_part_transform=_transform_biz,
                            )
                        else:
                            assert dept is not None
                            departments_q = sa.select(sa.cast(Department.id, sa.String))
                            all_dept_ids = [str(n) for n in await db.scalars(departments_q)]
                            unique_depts = await _run_sync(
                                lambda target_lf=raw_lf, col_name=dept: (
                                    target_lf.select(pl.col(col_name).cast(pl.String).alias("_dept"))
                                    .unique()
                                    .collect(engine="streaming")
                                )
                            )
                            dept_series = unique_depts["_dept"]
                            if (
                                dept_series.null_count()
                                or dept_series.str.strip_chars().eq("").any()
                                or not dept_series.is_in(all_dept_ids).all()
                            ):
                                raise AppError(ErrorCode.VALIDATION_FAILED, "存在无法映射的部门或工号，请核对整张表")
                            visible_q = departments_q.where(
                                scope_filter_all(
                                    ctx,
                                    (ANALYSIS_DATASET_READ, ORG_DEPARTMENT_READ, *permissions),
                                    domain_column=Department.id,
                                    owner_column=sa.null(),
                                )
                            )
                            allowed = frozenset(str(key) for key in await db.scalars(visible_q))
                            if not policy_access.uses_legacy_object_grants:
                                if policy_access.allowed_department_ids is not None:
                                    allowed = allowed & policy_access.allowed_department_ids
                                if policy_access.denied_department_ids:
                                    allowed = allowed - policy_access.denied_department_ids

                            def _transform_dept(
                                part_lf: pl.LazyFrame,
                                *,
                                pa: EffectiveDatasetAccess = policy_access,
                                d_col: str = dept,
                                allowed_set: frozenset[str] = allowed,
                                cols: tuple[str, ...] = (*external_fields, ROW_DEPARTMENT),
                            ) -> pl.LazyFrame:
                                d_expr = pl.col(d_col).cast(pl.String)
                                if not pa.uses_legacy_object_grants:
                                    return (
                                        _apply_policy_lazy_or_error(
                                            part_lf,
                                            pa,
                                            allowed_department_ids=allowed_set,
                                            department_id_column=d_col,
                                            preserve_internal_columns=(d_col,),
                                        )
                                        .with_columns(d_expr.alias(ROW_DEPARTMENT))
                                        .select(list(cols))
                                    )
                                return (
                                    part_lf.filter(d_expr.is_in(list(allowed_set)))
                                    .with_columns(d_expr.alias(ROW_DEPARTMENT))
                                    .select(list(cols))
                                )

                            cropped_lf = _transform_dept(raw_lf)
                            can_combine = True if policy_access.uses_legacy_object_grants else can_combine_op
                            can_cross = False if policy_access.uses_legacy_object_grants else can_combine_op
                            await _sink_lazy_to_workspace(
                                ws,
                                row.id,
                                cropped_lf,
                                fields=external_fields,
                                allowed=allowed,
                                scope_kind="department_domain",
                                combine_allowed=can_combine,
                                cross_source_combine=can_cross,
                                code_allowed=can_code,
                                restricted=_policy_restricted(policy_access),
                                raw_parts_to_unlink=raw_parts,
                                raw_part_transform=_transform_dept,
                            )
                    # 交接给子进程前严格物理销毁未裁剪原始分片目录，失败即阻断交接（绝不静默放行）
                    if raw_stage_dir is not None:
                        _destroy_raw_stage_dir_strict(raw_stage_dir)
                        raw_stage_dir = None
                finally:
                    # 异常/取消回滚路径兜底清理，不覆盖原始异常
                    if raw_stage_dir is not None and raw_stage_dir.exists():
                        shutil.rmtree(raw_stage_dir, ignore_errors=True)
                continue

            # 内置非涉人数据集（如 departments）：直接走既有受控加载，必要时晋升至外存输入目录
            loaded_view, _ = await _load(
                ctx,
                db,
                node.source_id,
                box,
                settings,
                permissions,
                structure_only=False,
                project_id=project_id,
                policy_override=(policy_overrides or {}).get(node.source_id),
                require_code_operation=node.source_id in code_sources,
                require_combine_operation=node.source_id in combine_sources,
            )
            views[row.id] = loaded_view
            if workspace is not None:
                await _stage_memory_view(workspace, row.id, loaded_view)
    except LimitExceeded as exc:
        if workspace is not None:
            workspace.cleanup()
        for d in raw_temp_dirs:
            if d.exists():
                shutil.rmtree(d, ignore_errors=True)
        raise AppError(ErrorCode.ANALYSIS_LIMIT, str(exc) or "分析超过外存容量上限，请缩小范围") from exc
    except BaseException:
        if workspace is not None:
            workspace.cleanup()
        for d in raw_temp_dirs:
            if d.exists():
                shutil.rmtree(d, ignore_errors=True)
        raise

    return views, (staged_sources if workspace is not None else None), workspace


async def authorized_dependency(
    ctx: TenantContext,
    db: AsyncSession,
    identifier: UUID,
    *,
    project_id: UUID | None = None,
    required_operation: str = "read",
) -> DatasetDefinition | None:
    dataset = await db.get(AnalysisDataset, identifier)
    if not dataset or not has_permission(ctx, ANALYSIS_DATASET_READ):
        return None
    definition = DatasetDefinition.model_validate(dataset.definition)
    all_cols = all_columns_for_definition(definition)
    policy_access = await evaluate_dataset_access(
        db,
        ctx=ctx,
        dataset=dataset,
        target_project_id=project_id,
        required_operation=required_operation,
        all_columns=all_cols,
    )
    if not policy_access.allowed:
        return None
    if (
        policy_access.uses_legacy_object_grants
        and not (
            await check_object_access(
                db,
                ctx=ctx,
                object_type=DATASET_OBJECT,
                object_id=identifier,
                owner_employee_id=dataset.owner_employee_id,
                manage_permission=ANALYSIS_DATASET_MANAGE,
            )
        ).can_read
    ):
        return None
    if not readable(ctx, definition, policy_access=policy_access):
        return None
    visible_fields = visible_fields_for_definition(definition, policy_access=policy_access)
    if not visible_fields:
        return None
    return definition


def node_types(ctx: TenantContext) -> dto.NodeTypes:
    # 目录含表单模板、公式函数元数据与代码样例，仅供画布使用。分析 AI 单独投影允许外发的元数据。
    require_permission(ctx, ANALYSIS_CANVAS_READ)
    return dto.NodeTypes(
        items=registry.specs(
            manage=has_permission(ctx, ANALYSIS_CANVAS_MANAGE), author=has_permission(ctx, ANALYSIS_PYTHON_AUTHOR)
        ),
        formula_functions=formula_function_specs(),
    )


async def load_canvas(
    ctx: TenantContext,
    db: AsyncSession,
    identifier: UUID,
    version: int | None,
    *,
    write: bool = False,
    owner: bool = False,
) -> AnalysisCanvas:
    require_permission(ctx, ANALYSIS_CANVAS_READ)
    row = await db.get(AnalysisCanvas, identifier, with_for_update=write)
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "画布不可用")
    access = await canvas_access(ctx, db, row)
    if not access.can_view:
        raise AppError(ErrorCode.NOT_FOUND, "画布不可用")
    if (write and not access.can_edit) or (owner and not access.is_owner):
        raise AppError(ErrorCode.PERMISSION_DENIED, "无权修改画布")
    if row.version != version:
        raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "画布已变更，请刷新后重试")
    return row


_PERMISSION_ISSUE_MESSAGES: dict[str, str] = {
    "code_forbidden": "缺少依赖来源数据集的代码分析权限（code）",
    "combine_forbidden": "所选数据源缺少跨来源组合授权（combine），无法关联、追加合并或执行组织匹配",
    "org_match_employee_denied": "经办工号匹配需要员工读取权限（user:employee:read）",
    "org_match_department_denied": "部门或当前主部门匹配需要部门读取权限（org:department:read）",
}


def invalid_plan(issues: list[Issue]) -> AppError:
    for issue in issues:
        if issue.code in _PERMISSION_ISSUE_MESSAGES:
            return AppError(
                ErrorCode.PERMISSION_DENIED,
                _PERMISSION_ISSUE_MESSAGES[issue.code],
                detail={"issues": [i.model_dump(mode="json") for i in issues]},
            )
    return AppError(
        ErrorCode.VALIDATION_FAILED,
        PersonReductionError.message
        if any(issue.code == PersonReductionError.code for issue in issues)
        else "画布校验失败，请检查标记的节点、端口或字段",
        detail={"issues": [i.model_dump(mode="json") for i in issues]},
    )


def stored_plan(row: AnalysisCanvas) -> Plan:
    try:
        plan = Plan.model_validate(row.definition)
        if not plan.sources or plan.dataset_ids != row.dataset_ids:
            raise ValueError("数据集依赖不一致")
        return plan
    except ValueError as exc:
        raise invalid_plan([Issue(code="invalid_definition")]) from exc


def _extract_asset_ref_uuids(value: object) -> tuple[set[UUID], set[UUID]]:
    """递归收集画布定义中引用的 rule_set_id 与 subflow_id（仅收集合法 UUID）。"""
    rule_ids: set[UUID] = set()
    subflow_ids: set[UUID] = set()
    stack: list[object] = [value]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            for k, v in cur.items():
                if k == "rule_set_id" and isinstance(v, str):
                    with contextlib.suppress(ValueError):
                        rule_ids.add(UUID(v))
                elif k == "subflow_id" and isinstance(v, str):
                    with contextlib.suppress(ValueError):
                        subflow_ids.add(UUID(v))
                else:
                    stack.append(v)
        elif isinstance(cur, list):
            stack.extend(cur)
    return rule_ids, subflow_ids


_NormalizeOp = Literal["strip", "lower", "upper", "collapse_space"]
_NORMALIZE_ENTRY_OP_MAP: dict[str, _NormalizeOp] = {
    "trim": "strip",
    "lower": "lower",
    "upper": "upper",
    "collapse_spaces": "collapse_space",
}


def convert_rule_entries_to_standardize_items(
    entries: Sequence[Mapping[str, Any]],
    rule_kind: AnalysisRuleKind,
    *,
    rule_version: int,
) -> list[StandardizationRuleItem]:
    """将规则集不可变版本的 StandardizationRuleEntry 列表确定性转换为 StandardizeNode 可执行规则。"""
    result: list[StandardizationRuleItem] = []
    exact_map: dict[str, str] = {}
    exact_case_sensitive = True

    for entry in entries:
        raw_kind = entry.get("kind")
        effective_kind = (
            str(raw_kind)
            if isinstance(raw_kind, str) and raw_kind
            else (rule_kind.value if rule_kind is not AnalysisRuleKind.COMPOSITE else "value_mapping")
        )
        if effective_kind == "value_mapping":
            target = entry.get("target")
            if not isinstance(target, str) or not target.strip():
                continue
            target_clean = target.strip()
            sources: list[str] = []
            raw_sources = entry.get("sources")
            if isinstance(raw_sources, list):
                sources.extend(s for s in raw_sources if isinstance(s, str) and s)
            raw_source = entry.get("source")
            if isinstance(raw_source, str) and raw_source:
                sources.append(raw_source)
            for src in sources:
                exact_map[src] = target_clean
            if entry.get("case_sensitive") is False:
                exact_case_sensitive = False
        elif effective_kind == "regex_replace":
            pattern = entry.get("pattern")
            if isinstance(pattern, str) and pattern:
                replacement = entry.get("replacement")
                result.append(
                    StandardizationRuleItem(
                        kind="regex_replace",
                        pattern=pattern,
                        replacement=replacement if isinstance(replacement, str) else "",
                    )
                )
        elif effective_kind == "normalize":
            op = entry.get("operation")
            if isinstance(op, str) and op:
                mapped = _NORMALIZE_ENTRY_OP_MAP.get(op)
                if mapped is None:
                    raise AppError(
                        ErrorCode.VALIDATION_FAILED,
                        f"规则集版本 v{rule_version} 包含当前标准化节点暂不支持的归一化算子（{op}），无法绑定",
                        detail={
                            "reason": "unsupported_rule_normalize_op",
                            "operation": op,
                            "rule_version": rule_version,
                        },
                    )
                result.append(StandardizationRuleItem(kind="normalize", operations=[mapped]))

    if exact_map:
        result.insert(
            0,
            StandardizationRuleItem(
                kind="exact_map",
                mapping=exact_map,
                case_sensitive=exact_case_sensitive,
            ),
        )

    if not result:
        result.append(StandardizationRuleItem(kind="normalize", operations=["strip"]))
    return result


def canonicalize_standardize_rules(rules: Sequence[StandardizationRuleItem]) -> tuple[tuple[Any, ...], ...]:
    """将 StandardizeNode 可执行规则规约为顺序敏感、忽略展示元数据的语义签名。

    注意：相邻 exact_map 在引擎中逐步执行，覆盖与串联语义均依赖顺序，绝不可合并为单条字典。
    """
    canonical: list[tuple[Any, ...]] = []
    for item in rules:
        if item.kind == "exact_map":
            cs = bool(item.case_sensitive)
            if cs:
                canonical.append(("exact_map", True, tuple(sorted(item.mapping.items()))))
            else:
                lower_map = {k.lower(): v for k, v in item.mapping.items()}
                lower_targets = tuple(sorted({v.lower() for v in item.mapping.values()}))
                canonical.append(("exact_map", False, tuple(sorted(lower_map.items())), lower_targets))
        elif item.kind == "regex_replace":
            canonical.append(("regex_replace", item.pattern or "", item.replacement))
        elif item.kind == "normalize":
            ops = tuple(item.operations)
            if canonical and canonical[-1][0] == "normalize":
                canonical[-1] = ("normalize", (*canonical[-1][1], *ops))
            else:
                canonical.append(("normalize", ops))
        else:
            canonical.append(
                (
                    "fuzzy_synonym",
                    tuple(item.canonical_values),
                    round(float(item.threshold), 6),
                    int(item.max_candidates),
                )
            )
    return tuple(canonical)


def _iter_bound_standardize_steps(
    prefix: str,
    steps: Sequence[Any],
    found: list[tuple[str, UUID, int | None, Sequence[StandardizationRuleItem]]],
    *,
    depth: int = 0,
) -> None:
    """递归收集子流程步骤中所有绑定了 rule_set_id 的 standardize 步骤；深度超限立即报错。"""
    if depth > 16:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            f"子流程节点「{prefix}」嵌套层级超过上限（最多 16 层）",
            detail={"reason": "subflow_max_depth_exceeded", "node_id": prefix},
        )
    for step in steps:
        if not isinstance(step, Mapping):
            continue
        step_type = step.get("type")
        cfg = step.get("config")
        if step_type == "standardize":
            if not isinstance(cfg, Mapping) or not cfg.get("rule_set_id"):
                continue
            try:
                parsed_step = StandardizeNode.model_validate(step)
            except ValidationError as exc:
                raise AppError(
                    ErrorCode.VALIDATION_FAILED,
                    f"子流程节点「{prefix}」内嵌标准化步骤配置无效",
                    detail={"reason": "invalid_subflow_standardize_node", "node_id": prefix},
                ) from exc
            if parsed_step.config.rule_set_id is not None:
                found.append(
                    (
                        f"{prefix}.{parsed_step.id}",
                        parsed_step.config.rule_set_id,
                        parsed_step.config.rule_version,
                        parsed_step.config.rules,
                    )
                )
        elif step_type == "subflow" and isinstance(cfg, Mapping):
            nested_steps = cfg.get("steps")
            if isinstance(nested_steps, Sequence) and not isinstance(nested_steps, (str, bytes)):
                step_id = str(step.get("id") or "subflow")
                _iter_bound_standardize_steps(f"{prefix}.{step_id}", nested_steps, found, depth=depth + 1)


def _iter_bound_standardize_nodes(plan: Plan) -> list[tuple[str, UUID, int | None, Sequence[StandardizationRuleItem]]]:
    """收集计划中所有绑定了 rule_set_id 的顶层及嵌套子流程内嵌 standardize 节点。"""
    found: list[tuple[str, UUID, int | None, Sequence[StandardizationRuleItem]]] = []
    for node in plan.nodes:
        if isinstance(node, StandardizeNode) and node.config.rule_set_id is not None:
            found.append((node.id, node.config.rule_set_id, node.config.rule_version, node.config.rules))
        elif isinstance(node, SubflowNode):
            _iter_bound_standardize_steps(node.id, node.config.steps, found)
    return found


async def verify_standardize_rule_bindings(
    ctx: TenantContext,
    db: AsyncSession,
    plan: Plan,
) -> None:
    """严格核验所有绑定 rule_set_id 的标准化节点：规则集存在可读、版本存在、实际计算规则与快照一致。"""
    bindings = _iter_bound_standardize_nodes(plan)
    if not bindings:
        return
    await verify_standardize_rule_binding_entries(ctx, db, bindings)


async def verify_standardize_rule_binding_entries(
    ctx: TenantContext,
    db: AsyncSession,
    bindings: Sequence[tuple[str, UUID, int | None, Sequence[StandardizationRuleItem]]],
) -> None:
    """按 (node_id, rule_set_id, rule_version, actual_rules) 核验规则集引用与计算规则一致性。"""
    if not bindings:
        return

    rule_set_ids = {rs_id for _, rs_id, _, _ in bindings}
    rule_sets = {
        row.id: row
        for row in (await db.scalars(sa.select(AnalysisRuleSet).where(AnalysisRuleSet.id.in_(rule_set_ids)))).all()
    }
    project_ids = {row.project_id for row in rule_sets.values() if row.project_id is not None}
    project_access = await evaluate_projects_access(db, ctx=ctx, project_ids=project_ids) if project_ids else {}

    version_pairs = {(rs_id, ver) for _, rs_id, ver, _ in bindings if ver is not None}
    ver_rows = (
        (
            await db.scalars(
                sa.select(AnalysisRuleVersion).where(
                    sa.tuple_(AnalysisRuleVersion.rule_set_id, AnalysisRuleVersion.version_no).in_(version_pairs)
                )
            )
        ).all()
        if version_pairs
        else []
    )
    versions_by_key: dict[tuple[UUID, int], AnalysisRuleVersion] = {
        (row.rule_set_id, int(row.version_no)): row for row in ver_rows
    }

    for node_id, rs_id, rule_ver, actual_rules in bindings:
        if rule_ver is None or rule_ver < 1:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                f"节点「{node_id}」绑定规则集时必须锁定明确版本号",
                detail={"reason": "missing_rule_version", "node_id": node_id, "rule_set_id": str(rs_id)},
            )
        rs_row = rule_sets.get(rs_id)
        if rs_row is None:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                f"节点「{node_id}」引用的标准化规则集不存在或无权访问",
                detail={"reason": "rule_set_not_found", "node_id": node_id, "rule_set_id": str(rs_id)},
            )
        if rs_row.project_id is not None:
            proj_acc = project_access.get(rs_row.project_id)
            if proj_acc is None or not proj_acc.can_read:
                raise AppError(
                    ErrorCode.VALIDATION_FAILED,
                    f"节点「{node_id}」引用的标准化规则集不存在或无权访问",
                    detail={"reason": "rule_set_not_found", "node_id": node_id, "rule_set_id": str(rs_id)},
                )
        ver_row = versions_by_key.get((rs_id, rule_ver))
        if ver_row is None:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                f"节点「{node_id}」引用的规则集版本 v{rule_ver} 不存在",
                detail={
                    "reason": "rule_version_not_found",
                    "node_id": node_id,
                    "rule_set_id": str(rs_id),
                    "rule_version": rule_ver,
                },
            )
        expected_items = convert_rule_entries_to_standardize_items(
            ver_row.rules_json or [],
            AnalysisRuleKind(rs_row.rule_kind),
            rule_version=rule_ver,
        )
        if canonicalize_standardize_rules(actual_rules) != canonicalize_standardize_rules(expected_items):
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                f"节点「{node_id}」的实际计算规则与所引用规则集 v{rule_ver} 不一致，"
                "请重新载入对应版本规则或解除规则集绑定",
                detail={
                    "reason": "rule_version_rules_mismatch",
                    "node_id": node_id,
                    "rule_set_id": str(rs_id),
                    "rule_version": rule_ver,
                },
            )


async def collect_verified_asset_ref_ids(
    ctx: TenantContext,
    db: AsyncSession,
    plan: Plan | dto.DraftPlan,
) -> set[UUID]:
    """核验画布中引用的 rule_set_id / subflow_id 真实存在且对调用者可见，防止伪造含手机号片段的 UUID 绕过常量防护。"""
    rule_ids, subflow_ids = _extract_asset_ref_uuids(plan.model_dump(mode="json"))
    verified: set[UUID] = set()
    if rule_ids:
        rows = (await db.scalars(sa.select(AnalysisRuleSet).where(AnalysisRuleSet.id.in_(rule_ids)))).all()
        for row in rows:
            if (
                row.project_id is None
                or (await evaluate_project_access(db, ctx=ctx, project_id=row.project_id)).can_read
            ):
                verified.add(row.id)
    if subflow_ids:
        rows = (await db.scalars(sa.select(AnalysisSubflow).where(AnalysisSubflow.id.in_(subflow_ids)))).all()
        for row in rows:
            if (
                row.project_id is None
                or (await evaluate_project_access(db, ctx=ctx, project_id=row.project_id)).can_read
            ):
                verified.add(row.id)
    return verified


def _strip_validated_uuid_refs(value: object, *, verified_ref_ids: set[UUID]) -> object:
    """递归移除经严格校验的对象引用键（rule_set_id/subflow_id 仅移除已核实存在的真实对象编号）。"""
    if isinstance(value, dict):
        cleaned: dict[str, object] = {}
        for k, v in value.items():
            if isinstance(v, str):
                if k == "dataset_id":
                    try:
                        UUID(v)
                        continue
                    except ValueError:
                        pass
                elif k in {"rule_set_id", "subflow_id"}:
                    try:
                        if UUID(v) in verified_ref_ids:
                            continue
                    except ValueError:
                        pass
            cleaned[k] = _strip_validated_uuid_refs(v, verified_ref_ids=verified_ref_ids)
        return cleaned
    if isinstance(value, list):
        return [_strip_validated_uuid_refs(item, verified_ref_ids=verified_ref_ids) for item in value]
    return value


def check_constants(
    plan: Plan | dto.DraftPlan,
    parameters: list[Parameter],
    name: str = "",
    *,
    verified_ref_ids: set[UUID] | None = None,
) -> None:
    raw = plan.model_dump(mode="json")
    definition = str(_strip_validated_uuid_refs(raw, verified_ref_ids=verified_ref_ids or set()))
    values_to_check = [
        name,
        definition,
        *(p.name for p in parameters),
        *(str(p.default_value) for p in parameters if p.default_value is not None),
    ]
    if any(re.search(r"[0-9]{7,}|@", value) for value in values_to_check):
        raise AppError(ErrorCode.VALIDATION_FAILED, "画布不得嵌入个人信息常量")


# 个人副本可以包含未完成的表达式，不注册 AI 工具，也不进入共享画布响应。
def draft_owner(
    ctx: TenantContext,
    canvas_id: UUID | None,
    *,
    project_id: UUID | None = None,
) -> tuple[sa.ColumnElement[bool], ...]:
    require_permission(ctx, ANALYSIS_CANVAS_READ)
    clauses: list[sa.ColumnElement[bool]] = [
        AnalysisDraft.account_id == ctx.require_human_account_id(),
        AnalysisDraft.employee_id == ctx.employee_id,
        AnalysisDraft.canvas_id == canvas_id,
    ]
    # BL-046：新建画布草稿（canvas_id IS NULL）按 project_id 分槽隔离（含独立区 NULL），互不覆盖。
    if canvas_id is None:
        clauses.append(
            AnalysisDraft.project_id.is_(None) if project_id is None else AnalysisDraft.project_id == project_id
        )
    return tuple(clauses)


async def draft_base(ctx: TenantContext, db: AsyncSession, payload: dto.DraftContent) -> AnalysisCanvas | None:
    require_permission(ctx, ANALYSIS_CANVAS_READ)
    require_permission(ctx, ANALYSIS_CANVAS_MANAGE)
    if not payload.canvas_id:
        return None
    # 草稿按自身修订号并发写入。正式版在核对后变化时，恢复和提交会重新检查基准版本。
    row = await load_canvas(ctx, db, payload.canvas_id, payload.version)
    if (
        not (await canvas_access(ctx, db, row)).can_edit
        or await authorized_dependencies(ctx, db, stored_plan(row).dataset_ids, project_id=row.project_id) is None
    ):
        raise AppError(ErrorCode.PERMISSION_DENIED, "无权编辑这份画布")
    if not has_permission(ctx, ANALYSIS_PYTHON_AUTHOR) and any(
        isinstance(n, PythonNode) for n in stored_plan(row).nodes
    ):
        raise AppError(ErrorCode.PERMISSION_DENIED, "编辑包含 Python 的画布需要分析开发权限")
    return row


async def dataset_versions(db: AsyncSession, ids: set[UUID]) -> dict[UUID, int]:
    if not ids:
        return {}
    rows = await db.execute(sa.select(AnalysisDataset.id, AnalysisDataset.version).where(AnalysisDataset.id.in_(ids)))
    return dict(rows.all())


async def dataset_input_versions(db: AsyncSession, ids: set[UUID]) -> dict[UUID, int]:
    """查询依赖数据集中的持久化文件数据集当前 input_version（非文件数据集不包含在映射中）。"""
    if not ids:
        return {}
    rows = (await db.scalars(sa.select(AnalysisDataset).where(AnalysisDataset.id.in_(ids)))).all()
    versions: dict[UUID, int] = {}
    for row in rows:
        definition = DatasetDefinition.model_validate(row.definition)
        if definition.file is not None:
            versions[row.id] = definition.file.input_version
    return versions


async def check_draft_sources(
    ctx: TenantContext,
    db: AsyncSession,
    versions: dict[UUID, int],
    *,
    lock: bool = False,
    project_id: UUID | None = None,
) -> None:
    ids = set(versions)
    if not ids:
        return
    if await authorized_dependencies(ctx, db, ids, lock=lock, project_id=project_id) is None:
        raise AppError(ErrorCode.PERMISSION_DENIED, "草稿数据集不可用")
    if await dataset_versions(db, ids) != versions:
        raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "草稿依赖的数据集已变更，请重新打开")


async def collect_source_refs(db: AsyncSession, graph: PlanGraph) -> dict[UUID, dto.SourceVersionRef]:
    """在当前只读事务快照中收集画布全部来源的版本元数据（不读取任何业务行）。"""
    dataset_ids = {node.config.dataset_id for node in graph.order if isinstance(node, DatasetNode)}
    rows_by_id: dict[UUID, AnalysisDataset] = {}
    if dataset_ids:
        rows = await db.scalars(sa.select(AnalysisDataset).where(AnalysisDataset.id.in_(dataset_ids)))
        rows_by_id = {row.id: row for row in rows}
    refs: dict[UUID, dto.SourceVersionRef] = {}
    for node in graph.order:
        if isinstance(node, DatasetNode) and node.source_id not in refs:
            row = rows_by_id.get(node.config.dataset_id)
            if row is not None:
                definition = DatasetDefinition.model_validate(row.definition)
                input_ver = (
                    definition.file.input_version
                    if definition.file
                    else definition.derived.snapshot_version
                    if definition.derived
                    else None
                )
                refs[node.source_id] = build_source_version_ref(
                    dataset_id=row.id,
                    name=row.name,
                    kind=definition.kind,
                    version=row.version,
                    input_version=input_ver,
                )
        elif isinstance(node, ExcelNode) and node.source_id not in refs:
            refs[node.source_id] = build_source_version_ref(
                dataset_id=None,
                name=node.label or f"本地临时表格（{node.id}）",
                kind="excel",
                version=None,
                input_version=None,
            )
    return refs


type NodeLog = tuple[Node, int, int, bool, bool]


async def evaluate(
    graph: PlanGraph,
    parameters: list[Parameter],
    request: dto.Run | None,
    views: dict[UUID, View],
    limits: Limits,
    schema_only: bool,
    logs: list[NodeLog],
    *,
    execution: Execution | None = None,
    tracker: runs.RunTracker | None = None,
    issues: list[Issue] | None = None,
    inference: runs.RunTracker | None = None,
    other_sources: dict[UUID, bool] | None = None,
    org_lookups: dict[str, pl.DataFrame] | None = None,
    evidence_context: EvidenceContext | None = None,
    preloaded_cache: dict[_Address, tuple[pl.DataFrame, dict[str, Any]]] | None = None,
    staged_sources: dict[UUID, StagedSource] | None = None,
    workspace: OutOfCoreWorkspace | None = None,
) -> dto.AnalysisResult:
    target = request.node_id if request else None
    try:
        deadline = monotonic() + limits.timeout_seconds
        active_slot_tracker = tracker or inference
        has_python_in_graph = any(isinstance(n, PythonNode) for n in graph.order)
        if active_slot_tracker is not None and schema_only and has_python_in_graph:
            validate_job = Job(limits, deadline=deadline)

            def _run_validate(_progress: Progress) -> None:
                with validate_job:
                    graph.validate(
                        views,
                        parameters,
                        request.parameters if request and not schema_only else None,
                        limits,
                        other_sources=other_sources,
                        org_lookups=org_lookups,
                        job=validate_job,
                    )

            await active_slot_tracker.supervise(validate_job, _run_validate)
        else:
            await asyncio.to_thread(
                graph.validate,
                views,
                parameters,
                request.parameters if request and not schema_only else None,
                limits,
                other_sources=other_sources,
                org_lookups=org_lookups,
            )
        if issues is not None and schema_only:
            issues.extend(graph.issues)
        elif graph.issues:
            raise invalid_plan(graph.issues)
        active_evidence = evidence_context or fallback_evidence_context(
            graph,
            run_id=str(request.run_id) if request is not None else str(uuid4()),
            execution_mode="schema_only" if schema_only else "full",
        )
        # 结合已校验的图形状重构可安全复用的预加载缓存状态（严格过滤涉人/查维/多部门行级归属/非完整截断帧）。
        reconstructed_cache: dict[_Address, State] = {}
        if preloaded_cache and not schema_only:
            for addr, (c_frame, c_meta) in preloaded_cache.items():
                checked_port = graph.states.get(addr)
                if checked_port is None:
                    continue
                shape = checked_port.shape
                if (
                    shape.hidden
                    or shape.view.person_key is not None
                    or shape.view.lookup is not None
                    or shape.person_aggregate
                    or checked_port.lookup_node is not None
                ):
                    continue
                if c_frame.schema != shape.visible(True).schema:
                    continue
                if not bool(c_meta.get("complete_frame", False)):
                    continue
                restored_frame = c_frame
                if ROW_DEPARTMENT in shape.view.frame.columns:
                    # 仅当全部行共享单一常量范围标签（如非涉人文件/外表的 business_scope）时安全还原隐含范围列；
                    # 逐行按多部门隔离的明细帧不从缓存还原，确保行级归属不丢失。
                    auth_depts = shape.view.authorized_departments
                    if auth_depts is None or len(auth_depts) != 1:
                        continue
                    (single_scope_tag,) = auth_depts
                    restored_frame = c_frame.with_columns(
                        pl.lit(single_scope_tag, dtype=pl.String).alias(ROW_DEPARTMENT)
                    )
                raw_notes = c_meta.get("notes")
                notes = tuple(str(x) for x in raw_notes) if isinstance(raw_notes, list) else shape.notes
                raw_eval = c_meta.get("evaluation")
                evaluation = raw_eval if isinstance(raw_eval, dict) else shape.evaluation
                raw_rc = c_meta.get("row_count")
                row_count = raw_rc if type(raw_rc) is int else (c_frame.height if not shape.grouped else None)
                reconstructed_cache[addr] = _dc_replace(
                    shape,
                    view=_dc_replace(shape.view, frame=restored_frame),
                    small_groups=int(c_meta.get("small_groups") or 0),
                    row_count=row_count,
                    notes=notes,
                    evaluation=evaluation,
                )

        results = PortResults(
            graph,
            limits,
            schema_only=schema_only,
            stream=tracker.stream if tracker else None,
            evidence_context=active_evidence,
            cached_addresses=frozenset(reconstructed_cache),
        )
        outputs: dict[tuple[str, str], State] = {}
        if inference:
            if not schema_only or request is not None:
                raise RuntimeError("隔离结构推导不允许传入运行请求")
            if issues:
                return dto.AnalysisResult(nodes=[])
            job = Job(limits, deadline=deadline)

            def infer(_progress: Progress) -> dict[tuple[str, str], State]:
                return run(
                    job,
                    graph,
                    views,
                    digest(graph.plan.model_dump_json()),
                    None,
                    lambda *_: None,
                    structure_parameters=parameters,
                    org_lookups=org_lookups,
                )

            # 取消时等隔离进程退出再释放名额，不产生业务执行记录。
            outputs = await inference.supervise(job, infer)
        elif not schema_only:
            if execution is None or request is None:
                raise RuntimeError("运行缺少授权输入")
            job = Job(limits, deadline=deadline, workspace=workspace)

            def work(progress: Progress) -> None:
                if staged_sources is not None:
                    run(
                        job,
                        graph,
                        views,
                        execution.scope,
                        request.port,
                        progress,
                        on_port=results.capture,
                        staged_sources=staged_sources,
                        workspace=workspace,
                    )
                elif org_lookups and reconstructed_cache:
                    run(
                        job,
                        graph,
                        views,
                        execution.scope,
                        request.port,
                        progress,
                        on_port=results.capture,
                        org_lookups=org_lookups,
                        cached_states=reconstructed_cache,
                    )
                elif org_lookups:
                    run(
                        job,
                        graph,
                        views,
                        execution.scope,
                        request.port,
                        progress,
                        on_port=results.capture,
                        org_lookups=org_lookups,
                    )
                elif reconstructed_cache:
                    run(
                        job,
                        graph,
                        views,
                        execution.scope,
                        request.port,
                        progress,
                        on_port=results.capture,
                        cached_states=reconstructed_cache,
                    )
                else:
                    run(
                        job,
                        graph,
                        views,
                        execution.scope,
                        request.port,
                        progress,
                        on_port=results.capture,
                    )

            if tracker:
                await tracker.supervise(job, work)
            else:
                await asyncio.to_thread(work, lambda *_: None)
            job.check()
            return results.result()
        # 结构推导不进入执行回调，也不产生样本与凭据。
        for node in graph.order:
            if target and target != node.id:
                continue
            ports = [
                port.name
                for port in node.info.outputs
                if (not request or not request.port or request.port == port.name)
                and (node.id, port.name) in graph.states
            ]
            if not ports:
                continue
            start = monotonic()
            logs.append((node, 0, 0, False, False))
            for name in ports:
                address = (node.id, name)
                state = outputs[address] if inference else graph.states[address].shape
                results.capture(node, name, state)
                if monotonic() > deadline:
                    raise TimeoutError("画布超时")
            logs[-1] = (node, int((monotonic() - start) * 1000), 0, False, True)
        return results.result()
    except (CombinationError, ProcessingError, OrgMatchError) as exc:
        raise invalid_plan([Issue(code=exc.code, node_id=exc.node_id, field=exc.field)]) from exc
    except WorkerCrashed as exc:
        raise AppError(ErrorCode.INTERNAL_ERROR, "分析进程异常退出，请联系管理员") from exc
    except OutOfCoreError as exc:
        if exc.code == "sandbox_violation":
            raise AppError(ErrorCode.ANALYSIS_ISOLATION, "分析外存沙箱拦截了未授权路径访问") from exc
        raise AppError(ErrorCode.VALIDATION_FAILED, exc.message) from exc
    except IsolationError as exc:
        raise AppError(ErrorCode.ANALYSIS_ISOLATION, "无法建立分析进程隔离，请联系管理员检查运行环境") from exc
    except (LimitExceeded, pl.exceptions.PanicException) as exc:
        raise AppError(ErrorCode.ANALYSIS_LIMIT, "分析超过资源上限，请缩小范围") from exc
    except TimeoutError as exc:
        raise AppError(ErrorCode.ANALYSIS_TIMEOUT, "分析运行超时，请缩小范围或单独预览节点") from exc
    except (ValueError, TypeError, pl.exceptions.PolarsError, OverflowError) as exc:
        raise AppError(ErrorCode.VALIDATION_FAILED, "分析节点参数或列结构不符合要求") from exc


async def evaluate_node_diff(
    graph: PlanGraph,
    parameters: list[Parameter],
    request: dto.Run,
    views: dict[UUID, View],
    limits: Limits,
    *,
    execution: Execution,
    tracker: runs.RunTracker | None = None,
    other_sources: dict[UUID, bool] | None = None,
    org_lookups: dict[str, pl.DataFrame] | None = None,
    category: NodeDiffRequestedCategory = "auto",
    page: int = 1,
    page_size: int = 20,
) -> NodeDiffResultPayload:
    """在独立隔离进程中执行目标节点同次上下游逐行差异核查，统一处理超时、资源上限与安全映射。"""
    deadline = monotonic() + limits.timeout_seconds
    try:
        await asyncio.to_thread(
            graph.validate,
            views,
            parameters,
            request.parameters,
            limits,
            other_sources=other_sources,
            org_lookups=org_lookups,
        )
        if graph.issues:
            raise invalid_plan(graph.issues)
        job = Job(limits, deadline=deadline)

        def work(_progress: Progress) -> NodeDiffResultPayload:
            return run_node_diff(
                job,
                graph,
                views,
                execution.scope,
                request.port,
                category=category,
                page=page,
                page_size=page_size,
                org_lookups=org_lookups,
            )

        if tracker:
            diff_payload = await tracker.supervise(job, work)
        else:
            diff_payload = await asyncio.to_thread(work, lambda *_: None)
        job.check()
        return diff_payload
    except (CombinationError, ProcessingError, OrgMatchError) as exc:
        raise invalid_plan([Issue(code=exc.code, node_id=exc.node_id, field=exc.field)]) from exc
    except WorkerCrashed as exc:
        raise AppError(ErrorCode.INTERNAL_ERROR, "分析进程异常退出，请联系管理员") from exc
    except IsolationError as exc:
        raise AppError(ErrorCode.ANALYSIS_ISOLATION, "无法建立分析进程隔离，请联系管理员检查运行环境") from exc
    except (LimitExceeded, pl.exceptions.PanicException) as exc:
        raise AppError(ErrorCode.ANALYSIS_LIMIT, "逐行差异核查超过资源上限，请缩小范围或减小每页行数") from exc
    except TimeoutError as exc:
        raise AppError(ErrorCode.ANALYSIS_TIMEOUT, "逐行差异核查超时，请缩小数据范围后重试") from exc
    except (ValueError, TypeError, pl.exceptions.PolarsError, OverflowError) as exc:
        raise AppError(ErrorCode.VALIDATION_FAILED, "分析节点参数或列结构不符合要求") from exc


_NODE = TypeAdapter[Node](Node)


async def resolve_draft_project_id(
    db: AsyncSession,
    ctx: TenantContext,
    row: AnalysisCanvas | None,
    payload: dto.DraftContent,
    *,
    require_create: bool = False,
    require_run: bool = False,
) -> UUID | None:
    """解析草稿生效的项目范围并在新项目画布场景下强校验项目成员角色与归档状态。"""
    if row is not None:
        if payload.project_id is not None and payload.project_id != row.project_id:
            raise AppError(ErrorCode.VALIDATION_FAILED, "草稿所属分析项目与原画布不一致")
        if row.project_id is not None and require_run:
            c_access = await canvas_access(ctx, db, row)
            if not c_access.can_view:
                raise AppError(ErrorCode.NOT_FOUND, "画布不可用")
            if not c_access.can_run:
                raise AppError(ErrorCode.PERMISSION_DENIED, "当前项目角色或分享权限无权运行画布")
            if not c_access.via_internal_share:
                proj = await evaluate_project_access(db, ctx=ctx, project_id=row.project_id)
                if not proj.can_read:
                    raise AppError(ErrorCode.NOT_FOUND, "画布不可用")
                if not proj.can_run:
                    raise AppError(ErrorCode.PERMISSION_DENIED, "当前项目角色无权运行画布")
        return row.project_id
    if payload.project_id is not None:
        proj = await evaluate_project_access(db, ctx=ctx, project_id=payload.project_id)
        if not proj.can_read:
            raise AppError(ErrorCode.NOT_FOUND, "分析项目不存在")
        # BL-046：已归档项目不允许新建、校验或预览未保存新画布草稿。
        if proj.archived:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "已归档项目不允许新建、校验或预览未保存画布草稿",
                detail={"reason": "project_archived"},
            )
        if require_create and not proj.can_create_assets:
            raise AppError(ErrorCode.PERMISSION_DENIED, "当前项目角色或归档状态不允许在项目中保存草稿")
        if require_run and not proj.can_run:
            raise AppError(ErrorCode.PERMISSION_DENIED, "当前项目角色无权运行画布")
        return payload.project_id
    return None


async def validate_candidate(
    ctx: TenantContext,
    db: AsyncSession,
    payload: dto.DraftContent,
    box: SecretBox,
    settings: Settings,
    *,
    inference: runs.RunTracker | None = None,
    tracker: runs.RunTracker | None = None,
    release_readonly_before_eval: bool = False,
) -> tuple[AnalysisCanvas | None, Plan | None, dto.DraftValidation]:
    row = await draft_base(ctx, db, payload)
    issues = []
    nodes: list[Node] = []
    for item in payload.definition.nodes:
        if item.type == "python":
            require_permission(ctx, ANALYSIS_PYTHON_AUTHOR)
        try:
            parsed_node = _NODE.validate_python(item.model_dump())
            if isinstance(parsed_node, SubflowNode) and subflow_contains_python(parsed_node):
                raise AppError(
                    ErrorCode.VALIDATION_FAILED,
                    "子流程暂不支持内嵌 Python 节点，请在主画布使用顶层 Python 节点并逐项确认",
                )
            nodes.append(parsed_node)
        except ValidationError as exc:
            for error in exc.errors(include_input=False, include_context=False):
                loc = error["loc"]
                field = (
                    str(loc[2]) if len(loc) > 2 and loc[1] == "config" and error["type"] != "extra_forbidden" else None
                )
                issues.append(Issue(code="invalid_config", node_id=item.id, field=field))
    target_project_id = await resolve_draft_project_id(db, ctx, row, payload)
    await check_draft_sources(ctx, db, payload.dataset_versions, project_id=target_project_id)
    if not any(isinstance(n, SourceNode) for n in nodes):
        return row, None, dto.DraftValidation(nodes=[], issues=[*issues, Issue(code="source_count")], sql_pending=[])
    # 不完整配置不进入受检计划。保留合法上游的结构，任何问题都阻断整图预览。
    ids = {n.id for n in nodes}
    plan = Plan(
        schema_version=2,
        nodes=nodes,
        edges=[e for e in payload.definition.edges if e.source in ids and e.target in ids]
        if issues
        else payload.definition.edges,
        positions=payload.definition.positions,
    )
    verified_refs = await collect_verified_asset_ref_ids(ctx, db, plan)
    check_constants(plan, payload.parameters, verified_ref_ids=verified_refs)
    await verify_standardize_rule_bindings(ctx, db, plan)
    graph = PlanGraph(plan)
    views = await authorized_sources(ctx, db, graph, box, settings, project_id=target_project_id)
    limits = analysis_limits(ctx)
    org_lookups, org_issues = await load_org_match_lookups(
        ctx,
        db,
        None,
        graph,
        max_rows=limits.source_max_rows,
        structure_only=True,
        execution_permissions=(ANALYSIS_CANVAS_READ,),
        raise_on_denied=False,
    )
    issues.extend(org_issues)
    source_refs = await collect_source_refs(db, graph)
    if release_readonly_before_eval and db.in_transaction():
        # 结束 REPEATABLE READ READ ONLY 快照事务后再进入 tracker.supervise，避免 checkpoint UPDATE 撞只读事务。
        await db.rollback()
    evidence_context = EvidenceContext(
        run_id=str(uuid4()),
        execution_mode="schema_only",
        source_refs=source_refs,
    )
    result = await evaluate(
        graph,
        payload.parameters,
        None,
        views,
        limits,
        True,
        [],
        issues=issues,
        tracker=tracker,
        inference=inference,
        org_lookups=org_lookups,
        evidence_context=evidence_context,
    )
    if inference:
        # 手工搭图可暂留仅有结构的涉人分支。提案不得把未汇总的涉人端口当作输出。
        connected = {(edge.source, edge.source_port) for edge in plan.edges}
        for address, state in graph.states.items():
            if state.person_related and not state.protected and address not in connected:
                issues.append(Issue(code="person_needs_aggregate", node_id=address[0], port=address[1]))
    validation = dto.DraftValidation(nodes=result.nodes, issues=issues, sql_pending=[])
    validation._ports = graph.states
    return row, plan, validation


def compute_python_lineage(plan: Plan, parameters: list[Parameter], node_id: str) -> str:
    """计算 Python/SQL 节点的上游血缘签名；定义无效时抛出标准校验错误。"""
    try:
        return lineage(plan, parameters, node_id)
    except ValueError as exc:
        raise invalid_plan([Issue(code="invalid_definition", node_id=node_id)]) from exc


def stamp_python_confirmation(
    ctx: TenantContext,
    node: PythonNode,
    version: int,
    clock: UtcClock,
) -> dict[str, object]:
    """为当前操作人生成指定版本 Python 节点代码的正式确认签章。"""
    require_permission(ctx, ANALYSIS_PYTHON_AUTHOR)
    return dto.Stamp(
        version=version,
        confirmed_code_sha256=digest(node.config.code),
        confirmed_by=ctx.employee_id,
        confirmed_at=read_clock(clock),
    ).model_dump(mode="json")


def pending_sql_drafts(plan: Plan, original: Plan | None, known: set[str]) -> list[str]:
    """识别相对旧版发生变动且涉及 AI 起草来源的 SQL 节点，要求逐项核对确认摘要。"""
    previous = {n.id: n for n in original.nodes if isinstance(n, SqlNode)} if original else {}
    pending: list[str] = []
    for node in plan.nodes:
        if not isinstance(node, SqlNode):
            continue
        before = previous.get(node.id)
        if before != node and (
            node.id in known
            or node.config.code_source == "ai_draft"
            or (before and before.config.code_source == "ai_draft")
        ):
            pending.append(node.id)
    return pending


def resolve_canvas_code_governance(
    ctx: TenantContext,
    *,
    plan: Plan,
    parameters: list[Parameter],
    original: Plan | None,
    existing_parameters: list[Parameter],
    existing_confirmations: Mapping[str, Any],
    existing_provenance: Mapping[str, Any],
    new_version: int,
    known: set[str],
    sql_confirmations: Mapping[str, str],
    clock: UtcClock,
    auto_stamp_new_user_python: bool,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """统一执行画布保存与三方合并共用的代码节点治理规则。

    覆盖：子流程禁嵌 Python、AI 起草 SQL 人工摘要确认与来源保持、Python 编写权限、
    AI Python 草稿来源不可篡改、同代码未确认草稿不可改标为用户编写、血缘一致才保留旧确认签章。
    """
    old = {n.id: n for n in original.nodes if isinstance(n, PythonNode)} if original else {}
    confirmations: dict[str, Any] = {}
    provenance: dict[str, Any] = {}
    pending_sql = pending_sql_drafts(plan, original, known)
    if old:
        require_permission(ctx, ANALYSIS_PYTHON_AUTHOR)
    drafts = {
        digest(n.config.code)
        for n in old.values()
        if n.config.code_source == "ai_draft" and n.id not in existing_confirmations
    }
    drafts.update(
        digest(n.config.code)
        for n in plan.nodes
        if isinstance(n, PythonNode) and n.config.code_source == "ai_draft" and old.get(n.id) != n
    )
    for node in plan.nodes:
        if isinstance(node, SubflowNode) and subflow_contains_python(node):
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "子流程暂不支持内嵌 Python 节点，请在主画布使用顶层 Python 节点并逐项确认",
            )
        if isinstance(node, SqlNode) and node.id in pending_sql:
            if sql_confirmations.get(node.id) != digest(node.config.sql):
                raise AppError(ErrorCode.VALIDATION_FAILED, "请先核对并确认 SQL 草稿")
            node.config.code_source = "ai_draft"
        if isinstance(node, PythonNode):
            require_permission(ctx, ANALYSIS_PYTHON_AUTHOR)
            previous = old.get(node.id)
            if previous != node and node.id in known and node.config.code_source != "ai_draft":
                raise AppError(ErrorCode.VALIDATION_FAILED, "请保留 AI 起草的 Python 来源并另行确认")
            if previous == node:
                if node.id not in existing_provenance:
                    raise AppError(
                        ErrorCode.VALIDATION_FAILED,
                        "已保存 Python 节点缺少来源审计记录，请重新确认代码后保存",
                        detail={"reason": "python_provenance_missing", "node_id": node.id},
                    )
                provenance[node.id] = existing_provenance[node.id]
            else:
                provenance[node.id] = dto.PythonProvenance(
                    version=new_version,
                    author_account_id=ctx.require_human_account_id(),
                    code_sha256=digest(node.config.code),
                    origin=node.config.code_source,
                ).model_dump(mode="json")
            if previous and previous.config.code_source == "ai_draft" and node.config.code_source != "ai_draft":
                raise AppError(ErrorCode.VALIDATION_FAILED, "不能更改草稿来源")
            if node.config.code_source == "user" and previous is None:
                if digest(node.config.code) in drafts:
                    raise AppError(ErrorCode.VALIDATION_FAILED, "请先显式确认相同代码的 Python 草稿")
                if auto_stamp_new_user_python:
                    confirmations[node.id] = stamp_python_confirmation(ctx, node, new_version, clock)
            elif (
                previous == node
                and node.id in existing_confirmations
                and original is not None
                and compute_python_lineage(original, existing_parameters, node.id)
                == compute_python_lineage(plan, parameters, node.id)
            ):
                confirmations[node.id] = existing_confirmations[node.id]
    return confirmations, provenance


async def validate_canvas_semantics_for_write(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    graph: PlanGraph,
    parameters: list[Parameter],
    project_id: UUID | None,
    box: SecretBox,
    settings: Settings,
) -> None:
    """统一执行画布保存与三方合并的语义、数据源授权、规则集版本核验、组织匹配权限与结构推演校验。"""
    await verify_standardize_rule_bindings(ctx, db, graph.plan)
    views = await authorized_sources(ctx, db, graph, box, settings, project_id=project_id)
    limits = analysis_limits(ctx)
    org_lookups, _ = await load_org_match_lookups(
        ctx,
        db,
        platform,
        graph,
        max_rows=limits.source_max_rows,
        structure_only=True,
        execution_permissions=(ANALYSIS_CANVAS_READ,),
        raise_on_denied=True,
    )
    await evaluate(graph, parameters, None, views, limits, True, [], org_lookups=org_lookups)
