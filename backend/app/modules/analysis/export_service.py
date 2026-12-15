"""后端可复核分析结果 Excel/CSV 导出、下载二次复核与源数据重算验证服务（P1-10 / #317，ADR 0004 / ADR 0024 第六节）。

不注册为 AI 工具：正式分析导出、二进制下载交付与重算复核涉及批量数据外流与实时权限复核，仅由显式用户接口触发。
严格边界：
1. 禁止未持久化零落盘临时表格（excel 节点）伪造可复核持久导出（422 拒绝）；
2. 全量计算在后端隔离进程按调用者实时权限完成，结果经公式注入防护生成真正 .xlsx（双工作表）或 UTF-8-SIG .csv；
3. 文件落盘与读取一律走 app.modules.files.service 公开接口，绝不直接触达底层存储实现；
4. 下载前强制二次复核画布/项目/来源 export 权限、字段策略未降权与行级范围未收窄，撤权或来源变更一律拒绝并写拒绝审计；
5. 重算验证按当前调用者实时权限从源数据重算并比对规范化哈希与核心指标，权限更窄时绝不泄露超范围原始数值。
"""

from __future__ import annotations

import asyncio
import contextlib
import csv
import hashlib
import io
import json
import logging
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import quote
from uuid import UUID, uuid4

import polars as pl
import sqlalchemy as sa
from fastapi.responses import Response
from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import TenantAuditAction, TenantContext, write_tenant_audit
from app.auth.analysis_access import (
    EffectiveDatasetAccess,
    evaluate_dataset_access,
    evaluate_project_access,
    intersect_dataset_access,
)
from app.auth.authorization import align_read_grants_to_snapshot, refresh_tenant_grants, scope_filter_all
from app.auth.field_policy import FieldPolicyLevel, is_field_level_at_least
from app.auth.guard import UtcClock, enter_tenant_write_guard, read_clock
from app.auth.object_access import check_object_access
from app.auth.permissions import (
    ANALYSIS_CANVAS_EXECUTE,
    ANALYSIS_CANVAS_READ,
    ANALYSIS_DATASET_MANAGE,
    ANALYSIS_DATASET_READ,
    ORG_DEPARTMENT_READ,
    USER_EMPLOYEE_READ,
)
from app.auth.tenant_audit import TenantAuditActorType, TenantAuditOutcome
from app.core.config_store import get_active_config_store
from app.core.errors import AppError, ErrorCode
from app.core.secret_box import SecretBox
from app.core.settings import Settings
from app.db.platform.accounts import PlatformAccount
from app.db.platform.tenants import Tenant
from app.db.tenant.analysis import (
    AnalysisCanvas,
    AnalysisDataset,
    AnalysisExport,
    AnalysisExportFormat,
    AnalysisFileBatch,
    AnalysisFileBatchStatus,
    DatasetRowScopeMode,
)
from app.db.tenant.departments import Department
from app.db.tenant.employees import Employee, EmployeeType
from app.db.tenant.files import FileCategory
from app.engine.analytics.combine import CombinationError
from app.engine.analytics.execution import Execution
from app.engine.analytics.graph import Issue, PlanGraph
from app.engine.analytics.isolated_plan import Progress
from app.engine.analytics.isolated_plan import run as run_isolated_plan
from app.engine.analytics.isolation import IsolationError, Job, LimitExceeded, WorkerCrashed
from app.engine.analytics.nodes import (
    DatasetNode,
    ExcelNode,
    PythonNode,
    Scalar,
    SortNode,
)
from app.engine.analytics.plan import Parameter, Plan, State, digest
from app.engine.analytics.processing import ProcessingError
from app.modules.analysis import runs
from app.modules.analysis import schemas as dto
from app.modules.analysis.org_match_service import (
    capture_org_match_scope,
    capture_org_match_scope_flags,
    load_org_match_lookups,
    org_match_scope_covers,
)
from app.modules.analysis.validation import (
    DATASET_OBJECT,
    all_columns_for_definition,
    analysis_limits,
    authorized_sources,
    canvas_access,
    code_contributing_sources,
    combine_contributing_sources,
    dataset_versions,
    has_permission,
    invalid_plan,
    readable,
    require_permission,
    stored_plan,
    visible_fields_for_definition,
)
from app.modules.exports import service as exports_service
from app.modules.files import service as files_service

logger = logging.getLogger(__name__)

XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
CSV_MEDIA_TYPE = "text/csv; charset=utf-8"

_FORMULA_DANGEROUS_START = ("=", "+", "-", "@", "\t", "\r")
_FORMULA_TRIMMED_START = ("=", "+", "-", "@")


def sanitize_spreadsheet_text(value: str) -> str:
    """移除 Excel 非法控制字符，并对公式注入危险前缀（= / + / - / @ / 制表 / 回车）强制前置单引号转义。"""
    cleaned = ILLEGAL_CHARACTERS_RE.sub("", value)
    if not cleaned:
        return cleaned
    trimmed = cleaned.lstrip(" \t\r\n")
    if cleaned[0] in _FORMULA_DANGEROUS_START or (trimmed and trimmed[0] in _FORMULA_TRIMMED_START):
        return f"'{cleaned}"
    return cleaned


def _format_cell_value_for_csv(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return ""
        return _canonical_decimal_str(value)
    return sanitize_spreadsheet_text(str(value))


def _canonical_decimal_str(value: float | int | Decimal) -> str:
    """将数值规范化为确定性十进制字符串（消除浮点尾差与 -0 差异）。"""
    dec = value if isinstance(value, Decimal) else Decimal(f"{float(value):.9f}")
    normalized = dec.normalize()
    if normalized == 0:
        return "0"
    text = format(normalized, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text in {"", "-0"} else text


def _canonical_cell(value: object) -> str | bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return None
        return _canonical_decimal_str(value)
    return str(value)


def compute_canonical_result_digest(
    frame: pl.DataFrame,
    *,
    suppressed: bool,
    order_sensitive: bool,
) -> tuple[str, dict[str, dict[str, str | int]]]:
    """计算分析节点输出结果的确定性规范化 SHA-256 与数值列汇总指标摘要。"""
    columns = list(frame.columns)
    text_dates = frame.with_columns(pl.col(pl.Date, pl.Datetime).cast(pl.String))
    raw_rows = text_dates.to_dicts()

    canonical_rows: list[list[str | bool | None]] = [
        [_canonical_cell(row.get(col)) for col in columns] for row in raw_rows
    ]

    if not order_sensitive and len(canonical_rows) > 1:
        canonical_rows.sort(
            key=lambda item: tuple("" if cell is None else f"{type(cell).__name__}:{cell}" for cell in item)
        )

    payload = {
        "schema_version": 1,
        "columns": columns,
        "row_count": frame.height,
        "suppressed": suppressed,
        "order_sensitive": order_sensitive,
        "rows": canonical_rows,
    }
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
    result_sha256 = hashlib.sha256(encoded).hexdigest()

    metric_summary: dict[str, dict[str, str | int]] = {}
    if not suppressed and frame.height > 0:
        for col, dtype in frame.schema.items():
            if dtype.is_numeric():
                series = frame[col].drop_nulls()
                if series.len() == 0:
                    continue
                total = series.sum()
                min_v = series.min()
                max_v = series.max()
                if (
                    isinstance(total, (int, float, Decimal))
                    and isinstance(min_v, (int, float, Decimal))
                    and isinstance(max_v, (int, float, Decimal))
                    and not (
                        (isinstance(total, float) and (math.isnan(total) or math.isinf(total)))
                        or (isinstance(min_v, float) and (math.isnan(min_v) or math.isinf(min_v)))
                        or (isinstance(max_v, float) and (math.isnan(max_v) or math.isinf(max_v)))
                    )
                ):
                    metric_summary[col] = {
                        "count": int(series.len()),
                        "sum": _canonical_decimal_str(total),
                        "min": _canonical_decimal_str(min_v),
                        "max": _canonical_decimal_str(max_v),
                    }
    return result_sha256, metric_summary


def _build_content_disposition(filename: str, *, ascii_fallback: str) -> str:
    safe_fallback = "".join(ch if 32 <= ord(ch) < 127 and ch not in {'"', "\\", ";"} else "_" for ch in ascii_fallback)
    safe_fallback = safe_fallback.strip(" .") or "analysis_export"
    encoded = quote(filename, safe="")
    return f"attachment; filename=\"{safe_fallback}\"; filename*=UTF-8''{encoded}"


def _build_download_filename(canvas_name: str, node_id: str, export_format: AnalysisExportFormat) -> str:
    raw = f"{canvas_name}_{node_id}.{export_format.value}"
    clean_name, _ = files_service.sanitize_attachment_filename(raw)
    return clean_name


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

    # 任何新增的拒绝部门或拒绝行组均视为范围收窄（fail-closed）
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
        # ADR 0024 与 ADR 0018 第 7 条：未迁移为五级显式策略的旧对象授权数据集一律禁止导出，严禁凭读授权绕过。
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
        # 导出计算、证据与二次复核一律以 run ∩ export 精确交集为准，杜绝仅准 run 的区域混入导出文件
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


def _required_extra_operations_by_source(graph: PlanGraph) -> dict[UUID, tuple[str, ...]]:
    """按目标导出子图拓扑计算每个依赖来源数据集实际必须具备的额外操作许可（combine、code）。"""
    code_ids = code_contributing_sources(graph)
    combine_ids = combine_contributing_sources(graph)
    dep_ids = {node.config.dataset_id for node in graph.order if isinstance(node, DatasetNode)}
    result: dict[UUID, tuple[str, ...]] = {}
    for ds_id in dep_ids:
        ops: list[str] = []
        if ds_id in combine_ids:
            ops.append("combine")
        if ds_id in code_ids:
            ops.append("code")
        result[ds_id] = tuple(ops)
    return result


def _resolve_snapshot_extra_operations_by_source(ev: Mapping[str, Any]) -> dict[UUID, tuple[str, ...]] | None:
    """从导出证据中的 plan_snapshot 与 sources 快照还原各来源所需额外操作（combine/code）；
    快照缺失或损坏时 fail-closed 返回 None。
    """
    raw_plan = ev.get("plan_snapshot")
    node_id = ev.get("node_id")
    if not isinstance(raw_plan, Mapping) or not isinstance(node_id, str) or not node_id:
        return None
    try:
        plan = Plan.model_validate(raw_plan)
        _, sub_graph = _extract_target_subplan(plan, node_id)
    except ValueError, AppError:
        return None
    by_source: dict[UUID, set[str]] = {
        ds_id: set(ops) for ds_id, ops in _required_extra_operations_by_source(sub_graph).items()
    }
    for snap in ev.get("sources") or ():
        if not isinstance(snap, Mapping) or not snap.get("dataset_id"):
            continue
        try:
            ds_id = UUID(str(snap["dataset_id"]))
        except ValueError:
            return None
        recorded = snap.get("required_operations")
        if isinstance(recorded, list):
            extra = {str(op) for op in recorded if str(op) in {"combine", "code"}}
            by_source.setdefault(ds_id, set()).update(extra)
    return {ds_id: tuple(sorted(ops)) for ds_id, ops in by_source.items()}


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


async def _caller_covers_export_baseline(
    ctx: TenantContext,
    db: AsyncSession,
    *,
    record: AnalysisExport,
    project_id: UUID | None,
    source_cache: dict[tuple[UUID, UUID | None], _EvaluatedSource | None],
    org_cache: dict[tuple[bool, bool], dict[str, Any]],
) -> bool:
    """判定非发起人当前实时数据权限（读/执行、code/combine、行范围、字段级别与 Q56 组织范围）是否覆盖导出基线。"""
    ev = record.evidence_json or {}
    snap_sources = ev.get("sources")
    if not isinstance(snap_sources, list) or not snap_sources:
        return False
    extra_ops_by_source = _resolve_snapshot_extra_operations_by_source(ev)
    if extra_ops_by_source is None:
        return False

    for snap in snap_sources:
        if not isinstance(snap, Mapping) or not snap.get("dataset_id"):
            return False
        ds_id = UUID(str(snap["dataset_id"]))
        cache_key = (ds_id, project_id)
        if cache_key in source_cache:
            evaluated = source_cache[cache_key]
        else:
            ds = await db.get(AnalysisDataset, ds_id)
            if ds is None:
                evaluated = None
            else:
                evaluated, _ = await _evaluate_source_for_export(
                    ctx,
                    db,
                    ds,
                    project_id=project_id,
                    require_export_operation=False,
                )
            source_cache[cache_key] = evaluated
        if evaluated is None:
            return False

        snap_field_levels = snap.get("field_levels") or {}
        for col, raw_snap_lvl in snap_field_levels.items():
            snap_lvl = FieldPolicyLevel(str(raw_snap_lvl))
            if snap_lvl is FieldPolicyLevel.HIDE:
                continue
            cur_lvl = evaluated.field_levels.get(str(col), FieldPolicyLevel.HIDE)
            if not is_field_level_at_least(cur_lvl, snap_lvl):
                return False

        snap_scope_detail = snap.get("row_scope_detail") or {}
        if not _is_row_scope_at_least(evaluated.row_scope_detail, snap_scope_detail):
            return False

        extra_ops = extra_ops_by_source.get(ds_id, ())
        if extra_ops:
            ds_obj = await db.get(AnalysisDataset, ds_id)
            if ds_obj is None:
                return False
            op_ok, _ = await _verify_extra_operations_cover_scope(
                ctx,
                db,
                ds_obj,
                definition=evaluated.definition,
                project_id=project_id,
                extra_operations=extra_ops,
                baseline_scope_detail=snap_scope_detail,
                uses_legacy_object_grants=evaluated.policy_access.uses_legacy_object_grants,
            )
            if not op_ok:
                return False

    covers_org, _ = await _org_match_scope_status(ctx, db, ev, scope_cache=org_cache)
    return covers_org


def _check_python_confirmed(row: AnalysisCanvas, plan: Plan) -> None:
    for node in plan.nodes:
        if isinstance(node, PythonNode):
            raw_prov = (row.python_provenance or {}).get(node.id)
            raw_stamp = (row.confirmations or {}).get(node.id)
            if not raw_prov or not raw_stamp:
                raise AppError(ErrorCode.PERMISSION_DENIED, "Python 代码尚未确认")
            source = dto.PythonProvenance.model_validate(raw_prov)
            stamp = dto.Stamp.model_validate(raw_stamp)
            if (
                not source.version <= stamp.version <= row.version
                or source.origin != node.config.code_source
                or source.code_sha256 != digest(node.config.code)
                or stamp.confirmed_code_sha256 != source.code_sha256
            ):
                raise AppError(ErrorCode.PERMISSION_DENIED, "Python 代码尚未确认")


async def _load_watermark_text(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    exported_at: datetime,
) -> str:
    account_id = ctx.require_human_account_id("分析导出仅供员工使用")
    tenant_name = (await platform.scalar(sa.select(Tenant.name).where(Tenant.id == ctx.tenant_id))) or "当前租户"
    username = (await platform.scalar(sa.select(PlatformAccount.username).where(PlatformAccount.id == account_id))) or (
        str(account_id)[:8]
    )
    display_name = (await db.scalar(sa.select(Employee.display_name).where(Employee.id == ctx.employee_id))) or username
    return exports_service.build_watermark_text(
        exporter_display_name=display_name,
        exporter_username=username,
        tenant_name=tenant_name,
        exported_at=exported_at,
    )


def _render_xlsx_with_evidence(
    *,
    frame: pl.DataFrame,
    suppressed: bool,
    watermark_text: str,
    export_id: UUID,
    evidence_payload: Mapping[str, Any],
    exported_at: datetime,
) -> bytes:
    """使用 openpyxl 生成包含「分析结果」与「复核依据」双工作表的标准 .xlsx 文件，并防公式注入。"""
    wb = Workbook(write_only=True)

    # 工作表 1：分析结果
    ws_result = wb.create_sheet(title="分析结果")
    for mark in (ws_result.oddHeader, ws_result.oddFooter, ws_result.evenHeader, ws_result.evenFooter):
        mark.center.text = watermark_text

    def _text_cell(ws: object, text: str) -> object:
        cell = WriteOnlyCell(ws, value=sanitize_spreadsheet_text(text))
        cell.data_type = "s"
        return cell

    def _data_cell(ws: object, val: object) -> object:
        if val is None:
            return WriteOnlyCell(ws, value=None)
        if isinstance(val, bool):
            return _text_cell(ws, "是" if val else "否")
        if isinstance(val, int):
            return WriteOnlyCell(ws, value=val)
        if isinstance(val, float):
            if math.isnan(val) or math.isinf(val):
                return WriteOnlyCell(ws, value=None)
            return WriteOnlyCell(ws, value=val)
        return _text_cell(ws, str(val))

    ws_result.append([_text_cell(ws_result, watermark_text)])
    headers = list(frame.columns)
    ws_result.append([_text_cell(ws_result, col) for col in headers])

    if suppressed:
        ws_result.append([_text_cell(ws_result, "—") for _ in headers])
    else:
        text_dates = frame.with_columns(pl.col(pl.Date, pl.Datetime).cast(pl.String))
        for row in text_dates.to_dicts():
            ws_result.append([_data_cell(ws_result, row.get(col)) for col in headers])

    # 工作表 2：复核依据
    ws_evidence = wb.create_sheet(title="复核依据")
    for mark in (ws_evidence.oddHeader, ws_evidence.oddFooter, ws_evidence.evenHeader, ws_evidence.evenFooter):
        mark.center.text = watermark_text

    ws_evidence.append([_text_cell(ws_evidence, "复核项目"), _text_cell(ws_evidence, "复核取值")])
    rule_versions = evidence_payload.get("rule_versions") or {}
    metric_def = evidence_payload.get("metric_definition") or {}
    sources = evidence_payload.get("sources") or []

    evidence_rows: list[tuple[str, str]] = [
        ("导出编号", str(export_id)),
        ("运行标识", str(evidence_payload.get("run_id", ""))),
        ("画布编号", str(evidence_payload.get("canvas_id") or "")),
        ("画布名称", str(evidence_payload.get("canvas_name", ""))),
        ("画布版本", str(evidence_payload.get("canvas_version", ""))),
        ("所属项目编号", str(evidence_payload.get("project_id") or "独立分析")),
        ("目标节点", str(evidence_payload.get("node_id", ""))),
        ("目标端口", str(evidence_payload.get("port", ""))),
        ("节点类型", str(evidence_payload.get("node_type", ""))),
        ("导出格式", str(evidence_payload.get("export_format", ""))),
        ("导出行数", str(evidence_payload.get("row_count", 0))),
        ("结果规范化 SHA-256", str(evidence_payload.get("result_sha256", ""))),
        ("计划快照 SHA-256", str(evidence_payload.get("plan_sha256", ""))),
        ("权限策略版本", str(rule_versions.get("auth_policy_revision", 0))),
        (
            "配置版本（平台/租户）",
            f"{rule_versions.get('platform_config_version', 0)} / {rule_versions.get('tenant_config_version', 0)}",
        ),
        ("最小分组保护阈值", str(rule_versions.get("min_group_size", 5))),
        ("是否触发小样本保护", "是" if metric_def.get("suppressed") else "否"),
        ("参数引用", json.dumps(evidence_payload.get("parameters") or {}, ensure_ascii=False, sort_keys=True)),
        ("输出列与类型", json.dumps(metric_def.get("columns") or {}, ensure_ascii=False, sort_keys=True)),
        ("分组维度", ", ".join(metric_def.get("dimensions") or [])),
        ("指标度量", ", ".join(metric_def.get("measures") or [])),
        ("导出时间", exports_service.format_export_datetime(exported_at)),
        ("导出水印", watermark_text),
    ]
    for idx, src in enumerate(sources, start=1):
        src_summary = {
            "dataset_id": src.get("dataset_id"),
            "name": src.get("name"),
            "kind": src.get("kind"),
            "version": src.get("version"),
            "input_version": src.get("input_version"),
            "row_scope_mode": src.get("row_scope_mode"),
            "row_scope_signature": src.get("row_scope_signature"),
            "required_operations": src.get("required_operations"),
            "field_levels": src.get("field_levels"),
        }
        evidence_rows.append(
            (
                f"依赖来源 {idx}",
                json.dumps(src_summary, ensure_ascii=False, sort_keys=True),
            )
        )

    for key_label, val_text in evidence_rows:
        ws_evidence.append([_text_cell(ws_evidence, key_label), _text_cell(ws_evidence, val_text)])

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _render_csv_bytes(*, frame: pl.DataFrame, suppressed: bool) -> bytes:
    """生成带 UTF-8 BOM（UTF-8-SIG）且经公式注入转义保护的标准 CSV 二进制内容。"""
    text_buf = io.StringIO()
    writer = csv.writer(text_buf, lineterminator="\r\n")
    headers = list(frame.columns)
    writer.writerow([sanitize_spreadsheet_text(col) for col in headers])
    if suppressed:
        writer.writerow(["—" for _ in headers])
    else:
        text_dates = frame.with_columns(pl.col(pl.Date, pl.Datetime).cast(pl.String))
        for row in text_dates.to_dicts():
            writer.writerow([_format_cell_value_for_csv(row.get(col)) for col in headers])
    return text_buf.getvalue().encode("utf-8-sig")


def _extract_target_subplan(plan: Plan, node_id: str) -> tuple[Plan, PlanGraph]:
    """裁剪出仅包含目标节点及其全部上游祖先的规范子图计划，消除多分支旁支来源缺失导致的 KeyError 与越界假设。"""
    full_graph = PlanGraph(plan, node_id)
    if full_graph.issues:
        raise invalid_plan(full_graph.issues)
    scope_ids = {node.id for node in full_graph.order}
    sub_plan = Plan(
        schema_version=plan.schema_version,
        nodes=list(full_graph.order),
        edges=[edge for edge in plan.edges if edge.source in scope_ids and edge.target in scope_ids],
        positions={k: v for k, v in plan.positions.items() if k in scope_ids},
    )
    sub_graph = PlanGraph(sub_plan, node_id)
    if sub_graph.issues:
        raise invalid_plan(sub_graph.issues)
    return sub_plan, sub_graph


async def _execute_target_node_full(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    plan: Plan,
    parameters: list[Parameter],
    parameter_values: dict[str, Scalar],
    node_id: str,
    port: str,
    run_id: UUID,
    canvas_id: UUID | None,
    canvas_version: int,
    project_id: UUID | None,
    recipe: bool,
    box: SecretBox,
    settings: Settings,
    clock: UtcClock,
    policy_overrides: Mapping[UUID, EffectiveDatasetAccess] | None = None,
) -> tuple[State, pl.DataFrame]:
    """在服务端按调用者实时权限（或 run ∩ export 交集覆盖）于隔离进程执行目标子图全量计算。"""
    sub_plan, graph = _extract_target_subplan(plan, node_id)
    target_node = next((n for n in graph.order if n.id == node_id), None)
    if target_node is None or port not in {p.name for p in target_node.info.outputs}:
        raise invalid_plan([Issue(code="unknown_output", node_id=node_id, port=port)])

    run_req = dto.Run(
        run_id=run_id,
        version=canvas_version,
        node_id=node_id,
        port=port,
        parameters=parameter_values,
    )
    views = await authorized_sources(
        ctx,
        db,
        graph,
        box,
        settings,
        request=run_req,
        clock=clock,
        project_id=project_id,
        policy_overrides=policy_overrides,
    )
    if sub_plan.sources.keys() != views.keys():
        raise AppError(ErrorCode.VALIDATION_FAILED, "目标导出子图来源与授权视图不一致")
    limits = analysis_limits(ctx)
    org_lookups, org_issues = await load_org_match_lookups(
        ctx,
        db,
        platform,
        graph,
        max_rows=limits.source_max_rows,
        structure_only=False,
        execution_permissions=(ANALYSIS_CANVAS_READ, ANALYSIS_CANVAS_EXECUTE),
    )
    if org_issues:
        raise invalid_plan(org_issues)
    versions = await dataset_versions(db, sub_plan.dataset_ids)
    config = get_active_config_store()
    execution = Execution(
        tenant=ctx.tenant_id,
        account=ctx.require_human_account_id("分析导出仅供员工使用"),
        employee=ctx.employee_id,
        policy=ctx.grants.policy_version,
        config=(config.platform_version, config.tenant_version(ctx.tenant_id)),
        dataset_versions={k: (versions[d] if d is not None else 1) for k, d in sub_plan.sources.items()},
        other_sources={},
        views=views,
        values=parameter_values,
        threshold=limits.threshold,
        mode="run",
        org_lookups=org_lookups,
    )
    # 结束只读快照，隔离执行不持有数据库事务连接
    await db.rollback()

    try:
        await asyncio.to_thread(
            graph.validate,
            views,
            parameters,
            parameter_values,
            limits,
            other_sources={},
        )
        if graph.issues:
            raise invalid_plan(graph.issues)

        async with runs.RunTracker(ctx, db, run_id, limits, canvas_id, candidate=False, stream=None) as tracker:
            tracker.prepare(graph, recipe)
            job = Job(limits)

            def _work(progress: Progress) -> dict[tuple[str, str], State]:
                return run_isolated_plan(
                    job,
                    graph,
                    views,
                    execution.scope,
                    port,
                    progress,
                    org_lookups=org_lookups or None,
                    full_target_rows=True,
                )

            outputs = await tracker.supervise(job, _work)
            job.check()
    except (CombinationError, ProcessingError) as exc:
        raise invalid_plan([Issue(code=exc.code, node_id=exc.node_id, field=exc.field)]) from exc
    except WorkerCrashed as exc:
        raise AppError(ErrorCode.INTERNAL_ERROR, "分析进程异常退出，请联系管理员") from exc
    except IsolationError as exc:
        raise AppError(ErrorCode.ANALYSIS_ISOLATION, "无法建立分析进程隔离，请联系管理员检查运行环境") from exc
    except LimitExceeded as exc:
        raise AppError(ErrorCode.EXPORT_ROW_LIMIT_EXCEEDED, "导出结果超过行数或资源上限，请缩小范围后重试") from exc
    except TimeoutError as exc:
        raise AppError(ErrorCode.ANALYSIS_TIMEOUT, "分析导出执行超时，请缩小范围或优化查询") from exc
    except (ValueError, TypeError, pl.exceptions.PolarsError, OverflowError) as exc:
        raise AppError(ErrorCode.VALIDATION_FAILED, "分析节点参数、列结构或资源限制不符合要求") from exc

    target_state = outputs.get((node_id, port))
    if target_state is None:
        raise AppError(ErrorCode.VALIDATION_FAILED, "未能获取目标端口计算结果")
    if target_state.view.person_key is not None:
        raise AppError(ErrorCode.PERMISSION_DENIED, "涉人明细结果不可直接导出，请先添加保护汇总节点")

    visible = target_state.visible(False)
    return target_state, visible


def _project_evidence_summary(row: AnalysisExport) -> dto.AnalysisExportEvidenceSummary:
    ev = row.evidence_json or {}
    rule_versions = ev.get("rule_versions") or {}
    metric_def = ev.get("metric_definition") or {}
    raw_sources = ev.get("sources") or []
    sources: list[dto.AnalysisExportSourceEvidence] = []
    for src in raw_sources:
        raw_levels = src.get("field_levels") or {}
        sources.append(
            dto.AnalysisExportSourceEvidence(
                dataset_id=UUID(str(src["dataset_id"])),
                name=str(src.get("name", "")),
                kind=src["kind"],
                version=int(src.get("version", 1)),
                input_version=int(src["input_version"]) if src.get("input_version") is not None else None,
                row_scope_mode=DatasetRowScopeMode(str(src.get("row_scope_mode", DatasetRowScopeMode.NONE.value))),
                row_scope_signature=str(src.get("row_scope_signature", "")),
                field_levels={str(k): FieldPolicyLevel(str(v)) for k, v in raw_levels.items()},
            )
        )
    return dto.AnalysisExportEvidenceSummary(
        canvas_id=row.canvas_id,
        canvas_name=str(ev.get("canvas_name", "")),
        canvas_version=row.canvas_version,
        project_id=row.project_id,
        node_id=row.node_id,
        port=row.port,
        node_type=str(ev.get("node_type", "")),
        is_recipe=bool(ev.get("is_recipe", False)),
        run_id=row.run_id,
        export_format=AnalysisExportFormat(row.export_format),
        row_count=row.row_count,
        result_sha256=row.result_sha256,
        order_sensitive=bool(ev.get("order_sensitive", False)),
        plan_sha256=str(ev.get("plan_sha256") or ("0" * 64)),
        parameters=dict(ev.get("parameters") or {}),
        auth_policy_revision=int(rule_versions.get("auth_policy_revision", 0)),
        platform_config_version=int(rule_versions.get("platform_config_version", 0)),
        tenant_config_version=int(rule_versions.get("tenant_config_version", 0)),
        min_group_size=int(rule_versions.get("min_group_size", 5)),
        columns={str(k): str(v) for k, v in (metric_def.get("columns") or {}).items()},
        dimensions=[str(d) for d in (metric_def.get("dimensions") or [])],
        measures=[str(m) for m in (metric_def.get("measures") or [])],
        suppressed=bool(metric_def.get("suppressed", False)),
        sources=sources,
    )


def _to_export_item(row: AnalysisExport) -> dto.AnalysisExportItem:
    ev = row.evidence_json or {}
    export_fmt = AnalysisExportFormat(row.export_format)
    file_name = str(ev.get("file_name") or _build_download_filename("analysis", row.node_id, export_fmt))
    file_size_bytes = int(ev.get("file_size_bytes", 0))
    return dto.AnalysisExportItem(
        id=row.id,
        canvas_id=row.canvas_id,
        project_id=row.project_id,
        canvas_version=row.canvas_version,
        node_id=row.node_id,
        port=row.port,
        export_format=AnalysisExportFormat(row.export_format),
        file_name=file_name,
        file_size_bytes=file_size_bytes,
        owner_account_id=row.owner_account_id,
        owner_employee_id=row.owner_employee_id,
        run_id=row.run_id,
        row_count=row.row_count,
        result_sha256=row.result_sha256,
        evidence=_project_evidence_summary(row),
        created_at=row.created_at,
    )


async def create_analysis_export(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    canvas_id: UUID,
    payload: dto.AnalysisExportCreate,
    box: SecretBox,
    settings: Settings,
    clock: UtcClock,
) -> dto.AnalysisExportItem:
    """在服务端实时全量计算目标节点，生成可复核 Excel/CSV 导出文件、落盘计配额并记录复核证据。"""
    if ctx.is_support_session:
        raise AppError(ErrorCode.PERMISSION_DENIED, "排障只读会话不可发起分析导出")
    actor_account_id = ctx.require_human_account_id("分析导出仅供员工使用")
    require_permission(ctx, ANALYSIS_CANVAS_READ)
    require_permission(ctx, ANALYSIS_CANVAS_EXECUTE)

    # 1. 一致性只读快照：核对画布、项目、临时输入红线与全部依赖来源的实时 export 权限
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)
    require_permission(ctx, ANALYSIS_CANVAS_READ)
    require_permission(ctx, ANALYSIS_CANVAS_EXECUTE)

    canvas = await db.get(AnalysisCanvas, canvas_id)
    if canvas is None:
        raise AppError(ErrorCode.NOT_FOUND, "画布不可用")
    c_access = await canvas_access(ctx, db, canvas)
    if not c_access.can_read:
        raise AppError(ErrorCode.NOT_FOUND, "画布不可用")
    if canvas.version != payload.version:
        raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "画布已变更，请刷新后重试")
    if canvas.project_id is not None:
        proj = await evaluate_project_access(db, ctx=ctx, project_id=canvas.project_id)
        if not proj.can_run:
            raise AppError(ErrorCode.PERMISSION_DENIED, "当前项目角色无权执行并导出该画布")

    plan = stored_plan(canvas)
    sub_plan, graph = _extract_target_subplan(plan, payload.node_id)
    _check_python_confirmed(canvas, sub_plan)
    target_node = next((n for n in graph.order if n.id == payload.node_id), None)
    if target_node is None or payload.port not in {p.name for p in target_node.info.outputs}:
        raise invalid_plan([Issue(code="unknown_output", node_id=payload.node_id, port=payload.port)])

    # ADR 0024 第六节：严禁含未持久化零落盘临时输入（excel 节点）伪造持久可复核导出
    if any(isinstance(node, ExcelNode) for node in graph.order):
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "含未持久化临时表格输入，无法生成可复核持久导出，请先显式保存为持久文件数据集",
            detail={"reason": "temp_excel_not_exportable"},
        )

    dep_dataset_ids = sorted({node.config.dataset_id for node in graph.order if isinstance(node, DatasetNode)})
    extra_ops_by_source = _required_extra_operations_by_source(graph)
    evaluated_sources: list[_EvaluatedSource] = []
    evaluated_by_id: dict[UUID, _EvaluatedSource] = {}
    for ds_id in dep_dataset_ids:
        ds = await db.get(AnalysisDataset, ds_id)
        if ds is None:
            raise AppError(ErrorCode.PERMISSION_DENIED, "画布依赖的数据集不存在或不可用")
        evaluated, denied_reason = await _evaluate_source_for_export(
            ctx,
            db,
            ds,
            project_id=canvas.project_id,
            require_export_operation=True,
        )
        if evaluated is None:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "缺少依赖来源数据集的导出权限，无法生成可复核导出",
                detail={"dataset_id": str(ds_id), "reason": denied_reason or "export_denied"},
            )
        op_ok, op_reason = await _verify_extra_operations_cover_scope(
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
                "依赖来源数据集缺少目标子图所需的组合或代码授权，无法生成可复核导出",
                detail={"dataset_id": str(ds_id), "reason": op_reason or "operation_denied"},
            )
        evaluated_sources.append(evaluated)
        evaluated_by_id[ds_id] = evaluated

    parameters_declared = [Parameter.model_validate(p) for p in canvas.parameters]
    canvas_id_val = canvas.id
    canvas_version_val = canvas.version
    canvas_name = canvas.name
    canvas_project_id = canvas.project_id
    canvas_is_recipe = canvas.is_recipe
    auth_policy_revision = ctx.grants.policy_version
    config = get_active_config_store()
    platform_config_version = config.platform_version
    tenant_config_version = config.tenant_version(ctx.tenant_id)
    min_group_size = analysis_limits(ctx).threshold
    plan_json_dict = sub_plan.model_dump(mode="json")
    plan_sha256 = digest(sub_plan.model_dump_json())

    now = read_clock(clock)
    watermark_text = await _load_watermark_text(ctx, db, platform, exported_at=now)
    org_match_scope = await capture_org_match_scope(
        ctx,
        db,
        graph,
        execution_permissions=(ANALYSIS_CANVAS_READ, ANALYSIS_CANVAS_EXECUTE),
    )

    # 2. 在隔离执行进程按与证据完全一致的 run ∩ export 范围全量计算目标子图（内部会结束只读快照）
    target_state, visible_frame = await _execute_target_node_full(
        ctx,
        db,
        platform,
        plan=sub_plan,
        parameters=parameters_declared,
        parameter_values=dict(payload.parameters),
        node_id=payload.node_id,
        port=payload.port,
        run_id=payload.run_id,
        canvas_id=canvas_id_val,
        canvas_version=canvas_version_val,
        project_id=canvas_project_id,
        recipe=canvas_is_recipe,
        box=box,
        settings=settings,
        clock=clock,
        policy_overrides={src.dataset_id: src.policy_access for src in evaluated_sources},
    )

    suppressed = target_state.hidden
    row_count = 0 if suppressed else visible_frame.height
    order_sensitive = isinstance(target_node, SortNode)
    result_sha256, metric_summary = compute_canonical_result_digest(
        visible_frame,
        suppressed=suppressed,
        order_sensitive=order_sensitive,
    )

    export_id = uuid4()
    download_name = _build_download_filename(canvas_name, payload.node_id, payload.export_format)
    evidence_sources = [
        {
            "dataset_id": str(src.dataset_id),
            "name": src.dataset_name,
            "kind": src.definition.kind,
            "version": src.dataset_version,
            "input_version": src.definition.file.input_version if src.definition.file else None,
            "active_batch_sha256s": list(src.active_batch_sha256s),
            "declared_columns": sorted(all_columns_for_definition(src.definition)),
            "row_scope_mode": src.policy_access.row_scope_mode.value,
            "row_scope_signature": src.row_scope_signature,
            "row_scope_detail": src.row_scope_detail,
            "required_operations": sorted({"run", "export", *extra_ops_by_source.get(src.dataset_id, ())}),
            "field_levels": {col: lvl.value for col, lvl in src.field_levels.items()},
        }
        for src in evaluated_sources
    ]

    evidence_payload: dict[str, Any] = {
        "schema_version": 1,
        "canvas_id": str(canvas_id_val),
        "canvas_name": canvas_name,
        "canvas_version": canvas_version_val,
        "project_id": str(canvas_project_id) if canvas_project_id else None,
        "node_id": payload.node_id,
        "port": payload.port,
        "node_type": target_node.type,
        "is_recipe": canvas_is_recipe,
        "run_id": str(payload.run_id),
        "export_format": payload.export_format.value,
        "file_name": download_name,
        "row_count": row_count,
        "result_sha256": result_sha256,
        "order_sensitive": order_sensitive,
        "plan_sha256": plan_sha256,
        "plan_snapshot": plan_json_dict,
        "parameters_declared": [p.model_dump(mode="json") for p in parameters_declared],
        "parameters": dict(payload.parameters),
        "rule_versions": {
            "auth_policy_revision": auth_policy_revision,
            "platform_config_version": platform_config_version,
            "tenant_config_version": tenant_config_version,
            "min_group_size": min_group_size,
        },
        "metric_definition": {
            "columns": {k: str(v) for k, v in visible_frame.schema.items()},
            "dimensions": list(target_state.view.dimensions),
            "measures": sorted(target_state.view.measures),
            "suppressed": suppressed,
            "metric_summary": metric_summary,
        },
        "sources": evidence_sources,
        "org_match_scope": org_match_scope,
        "created_at": now.isoformat(),
    }

    if payload.export_format is AnalysisExportFormat.XLSX:
        file_bytes = _render_xlsx_with_evidence(
            frame=visible_frame,
            suppressed=suppressed,
            watermark_text=watermark_text,
            export_id=export_id,
            evidence_payload=evidence_payload,
            exported_at=now,
        )
        mime_type = XLSX_MEDIA_TYPE
    else:
        file_bytes = _render_csv_bytes(frame=visible_frame, suppressed=suppressed)
        mime_type = CSV_MEDIA_TYPE

    evidence_payload["file_size_bytes"] = len(file_bytes)

    # 3. 切入写事务守卫，二次确认写前权限与版本未漂移，经 files_service.store_generated 落盘计配额并写审计
    ctx = (
        await enter_tenant_write_guard(ctx, platform, db, required_permission=ANALYSIS_CANVAS_EXECUTE, clock=clock)
    ).ctx
    require_permission(ctx, ANALYSIS_CANVAS_READ)
    write_now = read_clock(clock)

    live_canvas = await db.get(AnalysisCanvas, canvas_id)
    if live_canvas is None or not (await canvas_access(ctx, db, live_canvas)).can_read:
        raise AppError(ErrorCode.NOT_FOUND, "画布不可用")
    if live_canvas.version != payload.version:
        raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "画布已变更，请刷新后重试")
    for ds_id in dep_dataset_ids:
        ds = await db.get(AnalysisDataset, ds_id)
        if ds is None:
            raise AppError(ErrorCode.PERMISSION_DENIED, "依赖来源数据集已失效")
        rechecked, denied_reason = await _evaluate_source_for_export(
            ctx,
            db,
            ds,
            project_id=live_canvas.project_id,
            require_export_operation=True,
        )
        if rechecked is None:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "依赖来源数据集导出权限已变更，请重试",
                detail={"dataset_id": str(ds_id), "reason": denied_reason or "export_denied"},
            )
        orig_src = evaluated_by_id[ds_id]
        if not _is_row_scope_at_least(rechecked.row_scope_detail, orig_src.row_scope_detail):
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "依赖来源数据集导出范围或字段策略已收窄，请重试",
                detail={"dataset_id": str(ds_id), "reason": "export_scope_narrowed"},
            )
        op_ok, op_reason = await _verify_extra_operations_cover_scope(
            ctx,
            db,
            ds,
            definition=rechecked.definition,
            project_id=live_canvas.project_id,
            extra_operations=extra_ops_by_source.get(ds_id, ()),
            baseline_scope_detail=orig_src.row_scope_detail,
            uses_legacy_object_grants=rechecked.policy_access.uses_legacy_object_grants,
        )
        if not op_ok:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "依赖来源数据集所需组合或代码授权已变更或收窄，请重试",
                detail={"dataset_id": str(ds_id), "reason": op_reason or "operation_revoked"},
            )
    if org_match_scope.get("has_org_match"):
        covers_org, _ = await _org_match_scope_status(ctx, db, {"org_match_scope": org_match_scope})
        if not covers_org:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "组织匹配可见范围已变更，请重试",
                detail={"reason": "org_match_scope_narrowed"},
            )

    final_path: Path | None = None
    try:
        stored_file, final_path = await files_service.store_generated(
            db,
            platform,
            tenant_id=ctx.tenant_id,
            category=FileCategory.EXPORT,
            owner_account_id=actor_account_id,
            owner_employee_id=ctx.employee_id,
            filename=download_name,
            mime_type=mime_type,
            data=file_bytes,
            storage_root=settings.file_storage_root,
            bound_object_type="analysis_export",
            bound_object_id=str(export_id),
            now=write_now,
        )

        record = AnalysisExport(
            id=export_id,
            canvas_id=live_canvas.id,
            project_id=live_canvas.project_id,
            canvas_version=live_canvas.version,
            node_id=payload.node_id,
            port=payload.port,
            export_format=payload.export_format.value,
            stored_file_id=stored_file.id,
            owner_account_id=actor_account_id,
            owner_employee_id=ctx.employee_id,
            run_id=payload.run_id,
            row_count=row_count,
            result_sha256=result_sha256,
            evidence_json=evidence_payload,
            created_at=write_now,
        )
        db.add(record)
        await db.flush()
        response_item = _to_export_item(record)

        await write_tenant_audit(
            db,
            action=TenantAuditAction.ANALYSIS_EXPORT_CREATE,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=actor_account_id,
            actor_employee_id=ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="analysis_export",
            target_id=export_id,
            detail={
                "canvas_id": str(live_canvas.id),
                "canvas_version": live_canvas.version,
                "node_id": payload.node_id,
                "port": payload.port,
                "export_format": payload.export_format.value,
                "run_id": str(payload.run_id),
                "row_count": row_count,
                "result_sha256": result_sha256,
                "stored_file_id": str(stored_file.id),
                "dataset_ids": ",".join(str(i) for i in dep_dataset_ids),
                "reason": None,
            },
        )
        await db.commit()
    except BaseException:
        if final_path is not None:
            with contextlib.suppress(OSError):
                final_path.unlink()
        raise

    return response_item


async def list_analysis_exports(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    canvas_id: UUID | None = None,
    project_id: UUID | None = None,
    limit: int = 50,
) -> dto.AnalysisExportList:
    """列出当前用户有权查看的可复核分析导出记录与证据摘要。"""
    if ctx.is_support_session:
        raise AppError(ErrorCode.PERMISSION_DENIED, "排障只读会话不可查看分析导出记录")
    actor_account_id = ctx.require_human_account_id("分析导出仅供员工使用")

    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)
    require_permission(ctx, ANALYSIS_CANVAS_READ)

    if project_id is not None:
        proj = await evaluate_project_access(db, ctx=ctx, project_id=project_id)
        if not proj.can_read:
            raise AppError(ErrorCode.NOT_FOUND, "分析项目不存在")

    stmt = sa.select(AnalysisExport).order_by(AnalysisExport.created_at.desc(), AnalysisExport.id.desc())
    if canvas_id is not None:
        stmt = stmt.where(AnalysisExport.canvas_id == canvas_id)
    if project_id is not None:
        stmt = stmt.where(AnalysisExport.project_id == project_id)
    clamped_limit = max(1, min(limit, 200))
    scan_limit = min(clamped_limit * 4, 500)
    rows = (await db.scalars(stmt.limit(scan_limit))).all()

    canvas_cache: dict[UUID, tuple[bool, UUID | None]] = {}
    source_cache: dict[tuple[UUID, UUID | None], _EvaluatedSource | None] = {}
    org_cache: dict[tuple[bool, bool], dict[str, Any]] = {}
    items: list[dto.AnalysisExportItem] = []
    for row in rows:
        if len(items) >= clamped_limit:
            break
        if row.owner_account_id != actor_account_id:
            if row.canvas_id is None:
                continue
            canvas_info = canvas_cache.get(row.canvas_id)
            if canvas_info is None:
                cv = await db.get(AnalysisCanvas, row.canvas_id)
                if cv is not None and (await canvas_access(ctx, db, cv)).can_read:
                    proj_ok = True
                    if cv.project_id is not None:
                        proj_ok = (await evaluate_project_access(db, ctx=ctx, project_id=cv.project_id)).can_read
                    canvas_info = (proj_ok, cv.project_id)
                else:
                    canvas_info = (False, None)
                canvas_cache[row.canvas_id] = canvas_info
            can_read_canvas, cv_project_id = canvas_info
            if not can_read_canvas:
                continue
            # 严禁非发起人经列表接口绕过 verify 防泄露获取超范围导出的行数、哈希与证据明细
            if not await _caller_covers_export_baseline(
                ctx,
                db,
                record=row,
                project_id=cv_project_id,
                source_cache=source_cache,
                org_cache=org_cache,
            ):
                continue
        items.append(_to_export_item(row))

    return dto.AnalysisExportList(items=items)


async def _commit_download_denial(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    record: AnalysisExport,
    reason: str,
    error_code: ErrorCode,
    message: str,
) -> None:
    actor_account_id = ctx.require_human_account_id("分析导出仅供员工使用")
    await write_tenant_audit(
        db,
        action=TenantAuditAction.ANALYSIS_EXPORT_DOWNLOAD,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=actor_account_id,
        actor_employee_id=ctx.employee_id,
        outcome=TenantAuditOutcome.DENIED,
        denied_reason=reason,
        target_type="analysis_export",
        target_id=record.id,
        detail={
            "export_id": str(record.id),
            "canvas_id": str(record.canvas_id) if record.canvas_id else None,
            "export_format": record.export_format,
            "row_count": record.row_count,
            "result_sha256": record.result_sha256,
            "reason": reason,
        },
    )
    await db.commit()
    await platform.rollback()
    raise AppError(error_code, message, detail={"reason": reason})


async def download_analysis_export(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    export_id: UUID,
    settings: Settings,
    clock: UtcClock,
) -> Response:
    """下载前强制二次复核当前授权、画布/项目读权、依赖来源 export 权限与字段/行级策略，并校验文件完整性。"""
    _ = clock
    if ctx.is_support_session:
        raise AppError(ErrorCode.PERMISSION_DENIED, "排障只读会话不可下载分析导出文件")
    actor_account_id = ctx.require_human_account_id("分析导出仅供员工使用")

    record = await db.get(AnalysisExport, export_id)
    if record is None:
        raise AppError(ErrorCode.NOT_FOUND, "导出记录不存在")

    fresh_ctx = await refresh_tenant_grants(ctx, db, platform_session=platform)
    canvas = await db.get(AnalysisCanvas, record.canvas_id) if record.canvas_id is not None else None
    canvas_readable = bool(canvas is not None and (await canvas_access(fresh_ctx, db, canvas)).can_read)

    # ADR 0024 第六节：下载前必须复核导出发起人当前授权，严禁非发起人绕过发起人撤权下载他人文件
    if record.owner_account_id != actor_account_id:
        if not canvas_readable:
            raise AppError(ErrorCode.NOT_FOUND, "导出记录不存在")
        await _commit_download_denial(
            fresh_ctx,
            db,
            platform,
            record=record,
            reason="only_owner_can_download",
            error_code=ErrorCode.PERMISSION_DENIED,
            message="仅导出发起人可下载该导出文件，其他授权成员可查看证据、重算复核或按本人权限重新导出",
        )

    if not has_permission(fresh_ctx, ANALYSIS_CANVAS_READ) or not has_permission(fresh_ctx, ANALYSIS_DATASET_READ):
        await _commit_download_denial(
            fresh_ctx,
            db,
            platform,
            record=record,
            reason="permission_revoked",
            error_code=ErrorCode.PERMISSION_DENIED,
            message="当前账号分析查看权限已被撤销，旧导出文件不可下载",
        )

    if canvas is None:
        await _commit_download_denial(
            fresh_ctx,
            db,
            platform,
            record=record,
            reason="canvas_deleted",
            error_code=ErrorCode.EXPORT_STALE,
            message="原画布已被删除，无法完成下载授权复核，请重新分析导出",
        )

    assert canvas is not None
    if not canvas_readable:
        await _commit_download_denial(
            fresh_ctx,
            db,
            platform,
            record=record,
            reason="canvas_access_revoked",
            error_code=ErrorCode.PERMISSION_DENIED,
            message="您对原画布的访问权限已撤销，无法下载该导出文件",
        )

    if canvas.project_id is not None:
        proj = await evaluate_project_access(db, ctx=fresh_ctx, project_id=canvas.project_id)
        if not proj.can_read:
            await _commit_download_denial(
                fresh_ctx,
                db,
                platform,
                record=record,
                reason="project_access_revoked",
                error_code=ErrorCode.PERMISSION_DENIED,
                message="您已失去所属分析项目的访问权限，无法下载该导出文件",
            )

    ev = record.evidence_json or {}
    snap_sources = ev.get("sources")
    if not isinstance(snap_sources, list) or not snap_sources:
        await _commit_download_denial(
            fresh_ctx,
            db,
            platform,
            record=record,
            reason="missing_source_evidence",
            error_code=ErrorCode.EXPORT_STALE,
            message="导出记录缺少来源依据，无法完成下载前授权复核",
        )
    extra_ops_by_source = _resolve_snapshot_extra_operations_by_source(ev)
    if extra_ops_by_source is None:
        await _commit_download_denial(
            fresh_ctx,
            db,
            platform,
            record=record,
            reason="missing_plan_evidence",
            error_code=ErrorCode.EXPORT_STALE,
            message="导出记录缺少完整计划快照依据，无法完成下载前操作授权复核",
        )

    assert isinstance(snap_sources, list)
    assert extra_ops_by_source is not None
    for snap in snap_sources:
        ds_id = UUID(str(snap["dataset_id"]))
        ds = await db.get(AnalysisDataset, ds_id)
        if ds is None:
            await _commit_download_denial(
                fresh_ctx,
                db,
                platform,
                record=record,
                reason="source_deleted",
                error_code=ErrorCode.EXPORT_STALE,
                message="导出依赖的数据集已被删除，旧导出文件不可下载，请重新生成",
            )
        assert ds is not None
        evaluated, denied_reason = await _evaluate_source_for_export(
            fresh_ctx,
            db,
            ds,
            project_id=canvas.project_id,
            require_export_operation=True,
        )
        if evaluated is None:
            await _commit_download_denial(
                fresh_ctx,
                db,
                platform,
                record=record,
                reason=denied_reason or "source_export_revoked",
                error_code=ErrorCode.PERMISSION_DENIED,
                message="依赖来源数据集的访问或导出授权已撤销，无法下载该导出文件",
            )
        assert evaluated is not None

        # 核对持久文件数据集批次版本是否变更
        snap_input_ver = snap.get("input_version")
        cur_input_ver = evaluated.definition.file.input_version if evaluated.definition.file else None
        if snap_input_ver is not None and cur_input_ver != snap_input_ver:
            await _commit_download_denial(
                fresh_ctx,
                db,
                platform,
                record=record,
                reason="source_input_version_changed",
                error_code=ErrorCode.EXPORT_STALE,
                message="导出依赖的持久文件数据集已更新输入版本，请按最新数据重新导出",
            )

        # 核对字段策略未被降权或隐藏（plain -> mask/hide 或 mask -> hide 一律拒绝）
        snap_field_levels = snap.get("field_levels") or {}
        for col, raw_snap_lvl in snap_field_levels.items():
            snap_lvl = FieldPolicyLevel(str(raw_snap_lvl))
            if snap_lvl is FieldPolicyLevel.HIDE:
                continue
            cur_lvl = evaluated.field_levels.get(str(col), FieldPolicyLevel.HIDE)
            if not is_field_level_at_least(cur_lvl, snap_lvl):
                await _commit_download_denial(
                    fresh_ctx,
                    db,
                    platform,
                    record=record,
                    reason="field_policy_degraded",
                    error_code=ErrorCode.PERMISSION_DENIED,
                    message="导出包含的字段策略已收紧或隐藏，旧导出文件不可继续下载",
                )

        # 核对行级范围未被收窄
        snap_scope_detail = snap.get("row_scope_detail") or {}
        if not _is_row_scope_at_least(evaluated.row_scope_detail, snap_scope_detail):
            await _commit_download_denial(
                fresh_ctx,
                db,
                platform,
                record=record,
                reason="row_scope_narrowed",
                error_code=ErrorCode.PERMISSION_DENIED,
                message="您的数据访问范围已收窄，旧导出文件不可继续下载，请按当前权限重新生成",
            )

        # 核对目标子图实际依赖的 code / combine 操作许可仍完整覆盖原导出行列与字段范围
        op_ok, op_reason = await _verify_extra_operations_cover_scope(
            fresh_ctx,
            db,
            ds,
            definition=evaluated.definition,
            project_id=canvas.project_id,
            extra_operations=extra_ops_by_source.get(ds_id, ()),
            baseline_scope_detail=snap_scope_detail,
            uses_legacy_object_grants=evaluated.policy_access.uses_legacy_object_grants,
        )
        if not op_ok:
            await _commit_download_denial(
                fresh_ctx,
                db,
                platform,
                record=record,
                reason=op_reason or "operation_revoked",
                error_code=ErrorCode.PERMISSION_DENIED,
                message="导出依赖来源所需的代码或组合授权已撤销或收窄，旧导出文件不可继续下载，请重新生成",
            )

    # 核对 Q56 组织匹配可见范围未被收窄
    covers_org, _ = await _org_match_scope_status(fresh_ctx, db, ev)
    if not covers_org:
        await _commit_download_denial(
            fresh_ctx,
            db,
            platform,
            record=record,
            reason="org_match_scope_narrowed",
            error_code=ErrorCode.PERMISSION_DENIED,
            message="您的经办或部门匹配可见范围已收窄，旧导出文件不可继续下载，请按当前权限重新生成",
        )

    # 通过 files_service.read_bound_file_bytes 核对文件绑定关系与 SHA-256 完整性并读取字节
    export_fmt = AnalysisExportFormat(record.export_format)
    file_name = str(ev.get("file_name") or _build_download_filename(canvas.name, record.node_id, export_fmt))
    record_id_val = record.id
    raw_bytes = await files_service.read_bound_file_bytes(
        db,
        tenant_id=fresh_ctx.tenant_id,
        file_id=record.stored_file_id,
        object_type="analysis_export",
        object_id=str(record_id_val),
        storage_root=settings.file_storage_root,
    )

    await write_tenant_audit(
        db,
        action=TenantAuditAction.ANALYSIS_EXPORT_DOWNLOAD,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=actor_account_id,
        actor_employee_id=fresh_ctx.employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="analysis_export",
        target_id=record_id_val,
        detail={
            "export_id": str(record_id_val),
            "canvas_id": str(record.canvas_id) if record.canvas_id else None,
            "export_format": record.export_format,
            "row_count": record.row_count,
            "result_sha256": record.result_sha256,
            "reason": None,
        },
    )
    await db.commit()
    await platform.rollback()

    media_type = XLSX_MEDIA_TYPE if export_fmt is AnalysisExportFormat.XLSX else CSV_MEDIA_TYPE
    ascii_fallback = f"analysis_export_{record_id_val.hex[:8]}.{export_fmt.value}"
    return Response(
        content=raw_bytes,
        status_code=200,
        media_type=media_type,
        headers={
            "Content-Disposition": _build_content_disposition(file_name, ascii_fallback=ascii_fallback),
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
        },
    )


async def verify_analysis_export(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    export_id: UUID,
    box: SecretBox,
    settings: Settings,
    clock: UtcClock,
) -> dto.AnalysisExportVerifyResponse:
    """授权用户（含第二位授权充分的分析师）从当前源数据重算目标节点，复核结果哈希、行数与核心数值一致性。"""
    if ctx.is_support_session:
        raise AppError(ErrorCode.PERMISSION_DENIED, "排障只读会话不可执行分析导出复核")
    actor_account_id = ctx.require_human_account_id("分析导出复核仅供员工使用")
    require_permission(ctx, ANALYSIS_CANVAS_READ)
    require_permission(ctx, ANALYSIS_CANVAS_EXECUTE)

    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    fresh_ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)
    require_permission(fresh_ctx, ANALYSIS_CANVAS_READ)
    require_permission(fresh_ctx, ANALYSIS_CANVAS_EXECUTE)
    now = read_clock(clock)

    record = await db.get(AnalysisExport, export_id)
    if record is None:
        raise AppError(ErrorCode.NOT_FOUND, "导出记录不存在")

    record_id_val = record.id
    record_canvas_id = record.canvas_id
    record_owner_account_id = record.owner_account_id
    record_canvas_version = record.canvas_version
    record_node_id = record.node_id
    record_port = record.port
    record_row_count = record.row_count
    record_result_sha256 = record.result_sha256
    ev = dict(record.evidence_json or {})

    canvas = await db.get(AnalysisCanvas, record_canvas_id) if record_canvas_id is not None else None
    canvas_readable = bool(canvas is not None and (await canvas_access(fresh_ctx, db, canvas)).can_read)
    if record_owner_account_id != actor_account_id and not canvas_readable:
        raise AppError(ErrorCode.NOT_FOUND, "导出记录不存在")

    async def _finish_verify(
        *,
        verified: bool,
        status: dto.AnalysisExportVerifyStatus,
        reason: str,
        hash_matched: bool = False,
        row_count_matched: bool = False,
        metrics_matched: bool = False,
        expose_expected: bool = False,
        recomputed_row_count: int | None = None,
        recomputed_sha256: str | None = None,
    ) -> dto.AnalysisExportVerifyResponse:
        await db.rollback()
        await write_tenant_audit(
            db,
            action=TenantAuditAction.ANALYSIS_EXPORT_VERIFY,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=actor_account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="analysis_export",
            target_id=record_id_val,
            detail={
                "export_id": str(record_id_val),
                "canvas_id": str(record_canvas_id) if record_canvas_id else None,
                "verified": verified,
                "row_count": recomputed_row_count if recomputed_row_count is not None else 0,
                "result_sha256": recomputed_sha256,
                "reason": status,
            },
        )
        await db.commit()
        return dto.AnalysisExportVerifyResponse(
            export_id=record_id_val,
            verified=verified,
            status=status,
            reason=reason,
            hash_matched=hash_matched,
            row_count_matched=row_count_matched,
            metrics_matched=metrics_matched,
            expected_row_count=record_row_count if expose_expected else None,
            recomputed_row_count=recomputed_row_count,
            expected_result_sha256=record_result_sha256 if expose_expected else None,
            recomputed_result_sha256=recomputed_sha256,
            verified_at=now,
        )

    if canvas is None or not canvas_readable:
        return await _finish_verify(
            verified=False,
            status="canvas_unavailable",
            reason="原画布不存在或已无访问权限，无法从源数据重算复核",
        )

    canvas_id_val = canvas.id
    canvas_project_id = canvas.project_id
    if canvas_project_id is not None:
        proj = await evaluate_project_access(db, ctx=fresh_ctx, project_id=canvas_project_id)
        if not proj.can_run:
            return await _finish_verify(
                verified=False,
                status="insufficient_permission",
                reason="当前项目角色无权执行该画布，无法完成源数据重算复核",
            )

    raw_plan = ev.get("plan_snapshot")
    if not isinstance(raw_plan, dict):
        return await _finish_verify(
            verified=False,
            status="canvas_unavailable",
            reason="导出记录缺少计划快照依据，无法重算复核",
        )
    plan = Plan.model_validate(raw_plan)
    try:
        sub_plan, _ = _extract_target_subplan(plan, record_node_id)
    except AppError:
        return await _finish_verify(
            verified=False,
            status="canvas_unavailable",
            reason="导出记录中的目标子图无效，无法重算复核",
        )
    try:
        _check_python_confirmed(canvas, sub_plan)
    except AppError:
        return await _finish_verify(
            verified=False,
            status="insufficient_permission",
            reason="画布 Python 代码签章已失效，无法自动重算复核",
        )

    snap_sources = ev.get("sources") or []
    verify_policy_overrides: dict[UUID, EffectiveDatasetAccess] = {}
    scope_sufficient = True
    scope_strictly_wider = False
    any_missing_field_for_plan = False

    for snap in snap_sources:
        ds_id = UUID(str(snap["dataset_id"]))
        ds = await db.get(AnalysisDataset, ds_id)
        if ds is None:
            return await _finish_verify(
                verified=False,
                status="source_unavailable",
                reason="导出依赖的来源数据集已被删除，无法从源数据重算复核",
            )
        evaluated, _denied = await _evaluate_source_for_export(
            fresh_ctx,
            db,
            ds,
            project_id=canvas_project_id,
            require_export_operation=False,
        )
        if evaluated is None:
            return await _finish_verify(
                verified=False,
                status="insufficient_permission",
                reason="当前账号缺少部分来源数据集的执行权限，无法复核完整导出结果",
            )
        verify_policy_overrides[ds_id] = evaluated.policy_access

        snap_field_levels = snap.get("field_levels") or {}
        for col, raw_snap_lvl in snap_field_levels.items():
            snap_lvl = FieldPolicyLevel(str(raw_snap_lvl))
            cur_lvl = evaluated.field_levels.get(str(col), FieldPolicyLevel.HIDE)
            if snap_lvl is not FieldPolicyLevel.HIDE and not is_field_level_at_least(cur_lvl, snap_lvl):
                scope_sufficient = False
                if cur_lvl is FieldPolicyLevel.HIDE:
                    any_missing_field_for_plan = True
            elif not is_field_level_at_least(snap_lvl, cur_lvl):
                scope_strictly_wider = True

        snap_scope_detail = snap.get("row_scope_detail") or {}
        if not _is_row_scope_at_least(evaluated.row_scope_detail, snap_scope_detail):
            scope_sufficient = False
        elif not _is_row_scope_at_least(snap_scope_detail, evaluated.row_scope_detail):
            scope_strictly_wider = True

    covers_org, org_wider = await _org_match_scope_status(fresh_ctx, db, ev)
    if not covers_org:
        scope_sufficient = False
    elif org_wider:
        scope_strictly_wider = True

    parameters_declared = [Parameter.model_validate(p) for p in (ev.get("parameters_declared") or [])]
    parameters_values: dict[str, Scalar] = dict(ev.get("parameters") or {})
    order_sensitive = bool(ev.get("order_sensitive", False))

    if any_missing_field_for_plan:
        return await _finish_verify(
            verified=False,
            status="scope_narrower",
            reason="当前账号权限范围窄于导出基线（部分列已被隐藏或降权），无法复核完整导出结果",
            expose_expected=False,
        )

    try:
        target_state, visible_frame = await _execute_target_node_full(
            fresh_ctx,
            db,
            platform,
            plan=sub_plan,
            parameters=parameters_declared,
            parameter_values=parameters_values,
            node_id=record_node_id,
            port=record_port,
            run_id=uuid4(),
            canvas_id=canvas_id_val,
            canvas_version=record_canvas_version,
            project_id=canvas_project_id,
            recipe=bool(ev.get("is_recipe", False)),
            box=box,
            settings=settings,
            clock=clock,
            policy_overrides=verify_policy_overrides,
        )
    except AppError as exc:
        if not scope_sufficient or exc.code in {ErrorCode.PERMISSION_DENIED, ErrorCode.VALIDATION_FAILED}:
            return await _finish_verify(
                verified=False,
                status="scope_narrower" if not scope_sufficient else "insufficient_permission",
                reason="当前账号权限范围窄于导出基线或缺少所需字段权限，无法复核完整导出结果",
                expose_expected=False,
            )
        raise

    suppressed = target_state.hidden
    recomputed_row_count = 0 if suppressed else visible_frame.height
    recomputed_sha256, recomputed_metrics = compute_canonical_result_digest(
        visible_frame,
        suppressed=suppressed,
        order_sensitive=order_sensitive,
    )

    if not scope_sufficient:
        # 权限范围严格窄于导出基线时，绝不泄露原导出的行数、结果哈希或任何超范围数值！
        return await _finish_verify(
            verified=False,
            status="scope_narrower",
            reason="当前账号的数据范围或字段策略窄于导出基线，重算结果仅覆盖您获准的数据范围，无法确认与全量导出一致",
            hash_matched=False,
            row_count_matched=False,
            metrics_matched=False,
            expose_expected=False,
            recomputed_row_count=recomputed_row_count,
            recomputed_sha256=recomputed_sha256,
        )

    expected_metrics = (ev.get("metric_definition") or {}).get("metric_summary") or {}
    hash_matched = recomputed_sha256 == record_result_sha256
    row_count_matched = recomputed_row_count == record_row_count
    metrics_matched = recomputed_metrics == expected_metrics
    verified = hash_matched and row_count_matched and metrics_matched

    return await _finish_verify(
        verified=verified,
        status="verified" if verified else "data_changed",
        reason=(
            "从当前源数据重算复核通过：行数、结果规范化哈希与核心数值指标均与导出证据完全一致"
            if verified
            else (
                "当前账号的数据范围或字段级别宽于导出基线，重算结果覆盖范围大于原导出，无法按同口径直接判定数据是否变化"
                if scope_strictly_wider
                else "当前源数据或聚合结果已发生变化，重算结果与原导出证据不一致"
            )
        ),
        hash_matched=hash_matched,
        row_count_matched=row_count_matched,
        metrics_matched=metrics_matched,
        expose_expected=True,
        recomputed_row_count=recomputed_row_count,
        recomputed_sha256=recomputed_sha256,
    )


__all__ = [
    "CSV_MEDIA_TYPE",
    "XLSX_MEDIA_TYPE",
    "compute_canonical_result_digest",
    "create_analysis_export",
    "download_analysis_export",
    "list_analysis_exports",
    "sanitize_spreadsheet_text",
    "verify_analysis_export",
]
