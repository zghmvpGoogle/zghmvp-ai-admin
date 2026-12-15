"""分析来源行级范围、字段级别与 Q56 组织匹配范围基线核验辅助模块（供导出与派生血缘复用，无环依赖）。"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import TenantContext
from app.auth.analysis_access import (
    EffectiveDatasetAccess,
    evaluate_dataset_access,
    intersect_dataset_access,
)
from app.auth.authorization import scope_filter_all
from app.auth.field_policy import FieldPolicyLevel, is_field_level_at_least
from app.auth.object_access import check_object_access
from app.auth.permissions import (
    ANALYSIS_CANVAS_EXECUTE,
    ANALYSIS_CANVAS_READ,
    ANALYSIS_DATASET_MANAGE,
    ANALYSIS_DATASET_READ,
    ORG_DEPARTMENT_READ,
    USER_EMPLOYEE_READ,
)
from app.db.tenant.analysis import (
    AnalysisDataset,
    AnalysisFileBatch,
    AnalysisFileBatchStatus,
    DatasetRowScopeMode,
)
from app.db.tenant.departments import Department
from app.db.tenant.employees import Employee, EmployeeType
from app.modules.analysis import schemas as dto
from app.modules.analysis.dataset_meta import (
    DATASET_OBJECT,
    all_columns_for_definition,
    has_permission,
    readable,
    visible_fields_for_definition,
)
from app.modules.analysis.org_match_service import capture_org_match_scope_flags, org_match_scope_covers


def _serialize_row_scope_detail(
    access: EffectiveDatasetAccess,
    effective_department_ids: frozenset[str] | None,
) -> dict[str, Any]:
    serialized_grants: list[dict[str, Any]] = []
    for grant in access.effective_grants:
        grant_depts: list[str] | None = None
        if grant.row_scope_mode is DatasetRowScopeMode.DEPARTMENT_DOMAIN and effective_department_ids is not None:
            depts = (
                effective_department_ids & grant.allowed_department_ids
                if grant.allowed_department_ids is not None
                else effective_department_ids
            )
            grant_depts = sorted(depts)
        serialized_grants.append(
            {
                "row_scope_mode": grant.row_scope_mode.value,
                "filters": (
                    [{"column": f.column, "values": list(f.values)} for f in grant.row_scope_group.filters]
                    if grant.row_scope_group is not None
                    else []
                ),
                "effective_department_ids": grant_depts,
                "field_levels": {col: lvl.value for col, lvl in sorted(grant.field_levels.items())},
            }
        )
    return {
        "uses_legacy_grants": access.uses_legacy_object_grants,
        "row_scope_mode": access.row_scope_mode.value,
        "allowed_row_groups": [
            [{"column": f.column, "values": list(f.values)} for f in grp.filters] for grp in access.allowed_row_groups
        ],
        "denied_row_groups": [
            [{"column": f.column, "values": list(f.values)} for f in grp.filters] for grp in access.denied_row_groups
        ],
        "department_column": access.department_column,
        "effective_department_ids": sorted(effective_department_ids) if effective_department_ids is not None else None,
        "denied_department_ids": sorted(access.denied_department_ids),
        "grants": serialized_grants,
    }


def _row_scope_signature(scope_detail: Mapping[str, Any]) -> str:
    encoded = json.dumps(scope_detail, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _group_covered_by(
    target_filters: Sequence[Mapping[str, Any]],
    candidate_groups: Sequence[Sequence[Mapping[str, Any]]],
) -> bool:
    """判断一条导出时的 AND 业务键过滤组是否被候选允许组并集完全覆盖（支持单列值拆分，保守 fail-closed）。"""
    target_map: dict[str, set[str]] = {}
    for item in target_filters:
        col = str(item.get("column", ""))
        vals = {str(v) for v in item.get("values", [])}
        if not col or not vals:
            return False
        target_map[col] = vals

    cand_maps: list[dict[str, set[str]]] = []
    for cand in candidate_groups:
        cand_map: dict[str, set[str]] = {}
        valid = True
        for item in cand:
            col = str(item.get("column", ""))
            vals = {str(v) for v in item.get("values", [])}
            if not col or not vals:
                valid = False
                break
            cand_map[col] = vals
        if valid and cand_map:
            cand_maps.append(cand_map)

    def _single_covers(t_map: Mapping[str, set[str]]) -> bool:
        return any(all(col in t_map and t_map[col] <= cand_vals for col, cand_vals in cm.items()) for cm in cand_maps)

    if _single_covers(target_map):
        return True

    for split_col, split_vals in target_map.items():
        if len(split_vals) <= 1 or len(split_vals) > 64:
            continue
        if all(_single_covers({**target_map, split_col: {val}}) for val in split_vals):
            return True
    return False


def _serialized_grants_cover_one(
    candidates: Sequence[Mapping[str, Any]],
    target: Mapping[str, Any],
) -> bool:
    if not candidates:
        return False
    if any(str(c.get("row_scope_mode")) == DatasetRowScopeMode.ALL_ROWS.value for c in candidates):
        return True
    t_mode = str(target.get("row_scope_mode", DatasetRowScopeMode.NONE.value))
    if t_mode == DatasetRowScopeMode.ALL_ROWS.value:
        return False
    if t_mode == DatasetRowScopeMode.BUSINESS_KEY.value:
        t_filters = list(target.get("filters") or [])
        if not t_filters:
            return False
        cand_groups = [
            list(c.get("filters") or [])
            for c in candidates
            if str(c.get("row_scope_mode")) == DatasetRowScopeMode.BUSINESS_KEY.value and c.get("filters")
        ]
        return _group_covered_by(t_filters, cand_groups)
    if t_mode == DatasetRowScopeMode.DEPARTMENT_DOMAIN.value:
        t_depts = target.get("effective_department_ids")
        if t_depts is None:
            return False
        covered: set[str] = set()
        has_dept_cand = False
        for c in candidates:
            if str(c.get("row_scope_mode")) == DatasetRowScopeMode.DEPARTMENT_DOMAIN.value:
                c_depts = c.get("effective_department_ids")
                if c_depts is not None:
                    has_dept_cand = True
                    covered.update(str(v) for v in c_depts)
        return has_dept_cand and {str(v) for v in t_depts} <= covered
    return False


def _is_row_scope_at_least(
    current: Mapping[str, Any],
    baseline: Mapping[str, Any],
) -> bool:
    """保守判定当前行级与逐行字段绑定范围是否至少覆盖导出基线范围；无法证明覆盖时一律返回 False。"""
    cur_mode = str(current.get("row_scope_mode", DatasetRowScopeMode.NONE.value))
    base_mode = str(baseline.get("row_scope_mode", DatasetRowScopeMode.NONE.value))
    if cur_mode == DatasetRowScopeMode.NONE.value:
        return False

    cur_denies = list(current.get("denied_row_groups") or [])
    base_denies = list(baseline.get("denied_row_groups") or [])
    cur_denied_depts = set(current.get("denied_department_ids") or [])
    base_denied_depts = set(baseline.get("denied_department_ids") or [])

    if not (cur_denied_depts <= base_denied_depts):
        return False
    for deny_grp in cur_denies:
        if deny_grp not in base_denies and not _group_covered_by(deny_grp, base_denies):
            return False

    cur_grants = current.get("grants")
    base_grants = baseline.get("grants")
    if isinstance(cur_grants, list) and isinstance(base_grants, list) and cur_grants and base_grants:
        for bg in base_grants:
            if not _serialized_grants_cover_one(cur_grants, bg):
                return False
            bg_fields = bg.get("field_levels") or {}
            for col, raw_b_lvl in bg_fields.items():
                b_lvl = FieldPolicyLevel(str(raw_b_lvl))
                if b_lvl is FieldPolicyLevel.HIDE:
                    continue
                cur_at_least = [
                    cg
                    for cg in cur_grants
                    if is_field_level_at_least(
                        FieldPolicyLevel(str((cg.get("field_levels") or {}).get(col, FieldPolicyLevel.HIDE.value))),
                        b_lvl,
                    )
                ]
                if not _serialized_grants_cover_one(cur_at_least, bg):
                    return False
        return True

    if cur_mode == DatasetRowScopeMode.ALL_ROWS.value:
        return True
    if base_mode == DatasetRowScopeMode.ALL_ROWS.value:
        return False
    if base_mode == DatasetRowScopeMode.BUSINESS_KEY.value:
        if cur_mode != DatasetRowScopeMode.BUSINESS_KEY.value:
            return False
        base_groups = list(baseline.get("allowed_row_groups") or [])
        cur_groups = list(current.get("allowed_row_groups") or [])
        if not base_groups or not cur_groups:
            return False
        return all(_group_covered_by(grp, cur_groups) for grp in base_groups)
    if base_mode == DatasetRowScopeMode.DEPARTMENT_DOMAIN.value:
        if cur_mode != DatasetRowScopeMode.DEPARTMENT_DOMAIN.value:
            return False
        base_depts_raw = baseline.get("effective_department_ids")
        cur_depts_raw = current.get("effective_department_ids")
        if base_depts_raw is None or cur_depts_raw is None:
            return False
        return set(base_depts_raw) <= set(cur_depts_raw)
    return False


async def _effective_department_ids_for_dataset(
    ctx: TenantContext,
    db: AsyncSession,
    definition: dto.DatasetDefinition,
    policy_access: EffectiveDatasetAccess,
) -> frozenset[str] | None:
    """计算部门域模式（或旧对象授权）下当前用户在该数据集上实际可见的部门编号集合。"""
    if not (policy_access.uses_legacy_object_grants or policy_access.requires_department_domain):
        return None
    if definition.kind == "employees" or (definition.external and definition.external.person_related):
        stmt = (
            sa.select(sa.cast(Department.id, sa.String))
            .join(Employee, Employee.primary_department_id == Department.id)
            .where(
                Employee.employee_type == EmployeeType.MEMBER.value,
                scope_filter_all(ctx, (ORG_DEPARTMENT_READ,), domain_column=Department.id, owner_column=sa.null()),
                scope_filter_all(
                    ctx,
                    (ANALYSIS_DATASET_READ, USER_EMPLOYEE_READ),
                    domain_column=Employee.primary_department_id,
                    owner_column=Employee.id,
                ),
            )
            .distinct()
        )
    else:
        stmt = sa.select(sa.cast(Department.id, sa.String)).where(
            scope_filter_all(
                ctx,
                (ANALYSIS_DATASET_READ, ORG_DEPARTMENT_READ),
                domain_column=Department.id,
                owner_column=sa.null(),
            )
        )
    visible = frozenset(str(val) for val in (await db.scalars(stmt)).all())
    if not policy_access.uses_legacy_object_grants:
        if policy_access.allowed_department_ids is not None:
            visible = visible & policy_access.allowed_department_ids
        if policy_access.denied_department_ids:
            visible = visible - policy_access.denied_department_ids
    return visible


@dataclass(frozen=True, slots=True)
class _EvaluatedSource:
    dataset_id: UUID
    dataset_name: str
    dataset_version: int
    definition: dto.DatasetDefinition
    policy_access: EffectiveDatasetAccess
    row_scope_detail: dict[str, Any]
    row_scope_signature: str
    field_levels: dict[str, FieldPolicyLevel]
    active_batch_sha256s: tuple[str, ...]


async def _evaluate_source_for_export(
    ctx: TenantContext,
    db: AsyncSession,
    dataset: AnalysisDataset,
    *,
    project_id: UUID | None,
    require_export_operation: bool,
) -> tuple[_EvaluatedSource | None, str | None]:
    """统一评估单个依赖来源数据集的实时权限、字段级别与行级范围快照。"""
    if not has_permission(ctx, ANALYSIS_DATASET_READ):
        return None, "missing_dataset_read_permission"
    definition = dto.DatasetDefinition.model_validate(dataset.definition)
    all_cols = all_columns_for_definition(definition)

    run_access = await evaluate_dataset_access(
        db,
        ctx=ctx,
        dataset=dataset,
        target_project_id=project_id,
        required_operation="run",
        all_columns=all_cols,
    )
    if not run_access.allowed:
        return None, run_access.denied_reason or "run_denied"

    if require_export_operation:
        if run_access.uses_legacy_object_grants:
            return None, "legacy_grant_export_forbidden"
        export_access = await evaluate_dataset_access(
            db,
            ctx=ctx,
            dataset=dataset,
            target_project_id=project_id,
            required_operation="export",
            all_columns=all_cols,
        )
        if not export_access.allowed:
            return None, export_access.denied_reason or "export_denied"
        effective_access = intersect_dataset_access(
            run_access,
            export_access,
            satisfied_operations=frozenset({"run", "export"}),
        )
        if not effective_access.allowed:
            return None, effective_access.denied_reason or "export_run_scope_disjoint"
    else:
        effective_access = run_access

    if effective_access.uses_legacy_object_grants:
        obj_access = await check_object_access(
            db,
            ctx=ctx,
            object_type=DATASET_OBJECT,
            object_id=dataset.id,
            owner_employee_id=dataset.owner_employee_id,
            manage_permission=ANALYSIS_DATASET_MANAGE,
        )
        if not obj_access.can_read:
            return None, "object_grant_denied"

    if not readable(ctx, definition, policy_access=effective_access):
        return None, "source_not_readable"

    visible_fields = visible_fields_for_definition(definition, policy_access=effective_access)
    if not visible_fields:
        return None, "no_visible_fields"

    eff_depts = await _effective_department_ids_for_dataset(ctx, db, definition, effective_access)
    scope_detail = _serialize_row_scope_detail(effective_access, eff_depts)
    scope_sig = _row_scope_signature(scope_detail)

    field_levels = {col: effective_access.field_levels.get(col, FieldPolicyLevel.PLAIN) for col in all_cols}
    batch_shas: tuple[str, ...] = ()
    if definition.file is not None:
        rows = (
            await db.scalars(
                sa.select(AnalysisFileBatch.source_sha256)
                .where(
                    AnalysisFileBatch.dataset_id == dataset.id,
                    AnalysisFileBatch.status == AnalysisFileBatchStatus.ACTIVE.value,
                )
                .order_by(AnalysisFileBatch.batch_no.asc())
            )
        ).all()
        batch_shas = tuple(str(sha) for sha in rows)

    return (
        _EvaluatedSource(
            dataset_id=dataset.id,
            dataset_name=dataset.name,
            dataset_version=dataset.version,
            definition=definition,
            policy_access=effective_access,
            row_scope_detail=scope_detail,
            row_scope_signature=scope_sig,
            field_levels=field_levels,
            active_batch_sha256s=batch_shas,
        ),
        None,
    )


async def _verify_extra_operations_cover_scope(
    ctx: TenantContext,
    db: AsyncSession,
    dataset: AnalysisDataset,
    *,
    definition: dto.DatasetDefinition,
    project_id: UUID | None,
    extra_operations: Sequence[str],
    baseline_scope_detail: Mapping[str, Any],
    uses_legacy_object_grants: bool,
) -> tuple[bool, str | None]:
    """核验调用者当前对每个额外所需操作（combine/code）的授权是否完整覆盖目标基线行列与字段范围。"""
    if not extra_operations:
        return True, None
    if uses_legacy_object_grants:
        if "combine" in extra_operations:
            return False, "combine_operation_revoked"
        return True, None
    all_cols = all_columns_for_definition(definition)
    for op in extra_operations:
        op_access = await evaluate_dataset_access(
            db,
            ctx=ctx,
            dataset=dataset,
            target_project_id=project_id,
            required_operation=op,
            all_columns=all_cols,
        )
        if not op_access.allowed:
            return False, f"{op}_operation_revoked"
        op_eff_depts = await _effective_department_ids_for_dataset(ctx, db, definition, op_access)
        op_scope_detail = _serialize_row_scope_detail(op_access, op_eff_depts)
        if not _is_row_scope_at_least(op_scope_detail, baseline_scope_detail):
            return False, f"{op}_scope_narrowed"
    return True, None


async def _org_match_scope_status(
    ctx: TenantContext,
    db: AsyncSession,
    ev: Mapping[str, Any],
    *,
    scope_cache: dict[tuple[bool, bool], dict[str, Any]] | None = None,
) -> tuple[bool, bool]:
    """核对当前调用者的 Q56 组织匹配范围是否覆盖导出基线；返回 (covers_baseline, strictly_wider)。"""
    base_org = ev.get("org_match_scope")
    if not isinstance(base_org, Mapping):
        raw_plan = ev.get("plan_snapshot")
        if isinstance(raw_plan, Mapping):
            raw_nodes = raw_plan.get("nodes") or []
            if any(isinstance(n, Mapping) and n.get("type") == "org_match" for n in raw_nodes):
                return False, False
        return True, False

    if not base_org.get("has_org_match"):
        return True, False

    needs_employee = bool(base_org.get("needs_employee"))
    needs_department = bool(base_org.get("needs_department"))
    cache_key = (needs_employee, needs_department)
    cur_org = scope_cache.get(cache_key) if scope_cache is not None else None
    if cur_org is None:
        cur_org = await capture_org_match_scope_flags(
            ctx,
            db,
            needs_employee=needs_employee,
            needs_department=needs_department,
            execution_permissions=(ANALYSIS_CANVAS_READ, ANALYSIS_CANVAS_EXECUTE),
        )
        if scope_cache is not None:
            scope_cache[cache_key] = cur_org

    covers = org_match_scope_covers(cur_org, base_org)
    strictly_wider = covers and not org_match_scope_covers(base_org, cur_org)
    return covers, strictly_wider
