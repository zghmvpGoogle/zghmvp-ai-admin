"""第一阶段存量分析资产只读盘点与旧外表等效范围预检（P1-03 / #310，遵循 ADR 0024 第七节）。

不注册为 AI 工具：本模块仅用于维护窗口前的只读盘点、迁移预检与恢复前后一致性核对。
严格红线：
1. 仅读取租户元数据表，绝不连接外部业务数据库，绝不采集或输出任何业务数据行、口令或连接串；
2. 对无法唯一推导等效业务范围的存量外表，一律标记 `blocked_pending_manual_review`，
   严禁自动放宽为全租户可读或整表可读。
"""

from dataclasses import asdict, dataclass
from typing import Any, Literal
from uuid import UUID

import sqlalchemy as sa
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.tenant.analysis import AnalysisCanvas, AnalysisDataset, AnalysisDraft
from app.db.tenant.data_sources import DataSourceStatus, TenantDataSource
from app.db.tenant.departments import Department
from app.db.tenant.employees import Employee
from app.db.tenant.object_grants import ObjectGrant, ObjectGrantGranteeType, ObjectGrantObjectType
from app.modules.analysis.schemas import DatasetDefinition

DatasetCategory = Literal[
    "builtin_employees",
    "builtin_departments",
    "persistent_file_dataset",
    "external_person_related",
    "external_department_domain",
    "unclassified_or_ambiguous",
]

MigrationDisposition = Literal[
    "keep_protected_builtin",
    "keep_builtin_departments",
    "keep_five_level_file_dataset",
    "keep_person_protected_external",
    "derive_equivalent_department_scope",
    "blocked_pending_manual_review",
]


@dataclass(frozen=True, slots=True)
class DatasetInventoryItem:
    dataset_id: str
    version: int
    kind: str
    category: DatasetCategory
    disposition: MigrationDisposition
    source_id: str | None
    source_status: str | None
    person_related: bool
    has_department_column: bool
    has_employee_no_column: bool
    grant_count: int
    reasons: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class CanvasInventoryItem:
    canvas_id: str
    version: int
    is_recipe: bool
    node_count: int
    has_temp_excel_node: bool
    has_python_node: bool
    python_confirmation_count: int
    dependency_dataset_ids: tuple[str, ...]
    requires_python_reconfirmation: bool
    blocked_dependency_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class DraftInventoryItem:
    revision: str
    canvas_id: str | None
    has_temp_excel_node: bool
    dataset_version_keys: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class GrantBaselineEntry:
    object_type: str
    object_id: str
    grantee_type: str
    grantee_id: str
    access_level: str
    include_descendants: bool
    grantee_exists: bool


@dataclass(frozen=True, slots=True)
class TenantAnalysisInventory:
    datasets: tuple[DatasetInventoryItem, ...]
    canvases: tuple[CanvasInventoryItem, ...]
    drafts: tuple[DraftInventoryItem, ...]
    grants: tuple[GrantBaselineEntry, ...]
    summary: dict[str, int]
    pending_manual_review_dataset_ids: tuple[str, ...]
    python_reconfirmation_canvas_ids: tuple[str, ...]

    def to_safe_dict(self) -> dict[str, Any]:
        """导出纯结构与 ID 级盘点摘要，不含任何业务数据行、名称文本或凭据。"""
        return asdict(self)


@dataclass(frozen=True, slots=True)
class PermissionBaselineExpectation:
    """迁移前后逐项权限与统计预期快照（用于验收旧外表防放宽红线）。"""

    actor_id: str
    dataset_id: str
    allowed_department_ids: frozenset[str]
    visible_row_count: int
    total_measure_value: float


@dataclass(frozen=True, slots=True)
class BaselineComparisonReport:
    passed: bool
    regressions: tuple[str, ...]


def _extract_node_types(definition: dict[str, Any]) -> list[str]:
    nodes = definition.get("nodes")
    if not isinstance(nodes, list):
        return []
    return [str(node["type"]) for node in nodes if isinstance(node, dict) and isinstance(node.get("type"), str)]


async def inspect_tenant_analysis_inventory(db: AsyncSession) -> TenantAnalysisInventory:
    """只读盘点单个租户库内的分析数据集、画布/配方、个人草稿与对象授权。"""
    sources = {
        row.id: row for row in (await db.scalars(sa.select(TenantDataSource).order_by(TenantDataSource.id))).all()
    }
    department_ids = set((await db.scalars(sa.select(Department.id))).all())
    employee_ids = set((await db.scalars(sa.select(Employee.id))).all())
    raw_grants = (
        await db.scalars(
            sa.select(ObjectGrant)
            .where(
                ObjectGrant.object_type.in_(
                    (ObjectGrantObjectType.ANALYSIS_DATASET, ObjectGrantObjectType.ANALYSIS_CANVAS)
                )
            )
            .order_by(
                ObjectGrant.object_type,
                ObjectGrant.object_id,
                ObjectGrant.grantee_type,
                ObjectGrant.grantee_id,
            )
        )
    ).all()

    grants_by_dataset: dict[UUID, list[ObjectGrant]] = {}
    grant_entries: list[GrantBaselineEntry] = []
    for grant in raw_grants:
        exists = (
            grant.grantee_id in department_ids
            if grant.grantee_type == ObjectGrantGranteeType.DEPARTMENT.value
            else grant.grantee_id in employee_ids
        )
        grant_entries.append(
            GrantBaselineEntry(
                object_type=grant.object_type.value,
                object_id=str(grant.object_id),
                grantee_type=grant.grantee_type,
                grantee_id=str(grant.grantee_id),
                access_level=grant.access_level,
                include_descendants=grant.include_descendants,
                grantee_exists=exists,
            )
        )
        if grant.object_type == ObjectGrantObjectType.ANALYSIS_DATASET:
            grants_by_dataset.setdefault(grant.object_id, []).append(grant)

    raw_datasets = (await db.scalars(sa.select(AnalysisDataset).order_by(AnalysisDataset.id))).all()
    dataset_items: list[DatasetInventoryItem] = []
    blocked_dataset_ids: set[str] = set()
    external_dataset_ids: set[str] = set()

    for ds in raw_datasets:
        ds_grants = grants_by_dataset.get(ds.id, [])
        reasons: list[str] = []
        source_obj = sources.get(ds.source_id) if ds.source_id else None
        source_status = source_obj.status if source_obj else None

        try:
            parsed = DatasetDefinition.model_validate(ds.definition)
        except ValidationError:
            reasons.append("definition_invalid_or_legacy_unknown")
            ds_id = str(ds.id)
            blocked_dataset_ids.add(ds_id)
            dataset_items.append(
                DatasetInventoryItem(
                    dataset_id=ds_id,
                    version=ds.version,
                    kind=str(ds.definition.get("kind", "unknown")) if isinstance(ds.definition, dict) else "unknown",
                    category="unclassified_or_ambiguous",
                    disposition="blocked_pending_manual_review",
                    source_id=str(ds.source_id) if ds.source_id else None,
                    source_status=source_status,
                    person_related=False,
                    has_department_column=False,
                    has_employee_no_column=False,
                    grant_count=len(ds_grants),
                    reasons=tuple(reasons),
                )
            )
            continue

        if parsed.kind == "employees":
            dataset_items.append(
                DatasetInventoryItem(
                    dataset_id=str(ds.id),
                    version=ds.version,
                    kind=parsed.kind,
                    category="builtin_employees",
                    disposition="keep_protected_builtin",
                    source_id=None,
                    source_status=None,
                    person_related=True,
                    has_department_column=False,
                    has_employee_no_column=False,
                    grant_count=len(ds_grants),
                    reasons=(),
                )
            )
            continue

        if parsed.kind == "departments":
            dataset_items.append(
                DatasetInventoryItem(
                    dataset_id=str(ds.id),
                    version=ds.version,
                    kind=parsed.kind,
                    category="builtin_departments",
                    disposition="keep_builtin_departments",
                    source_id=None,
                    source_status=None,
                    person_related=False,
                    has_department_column=False,
                    has_employee_no_column=False,
                    grant_count=len(ds_grants),
                    reasons=(),
                )
            )
            continue

        if parsed.kind == "file":
            dataset_items.append(
                DatasetInventoryItem(
                    dataset_id=str(ds.id),
                    version=ds.version,
                    kind=parsed.kind,
                    category="persistent_file_dataset",
                    disposition="keep_five_level_file_dataset",
                    source_id=None,
                    source_status=None,
                    person_related=False,
                    has_department_column=False,
                    has_employee_no_column=False,
                    grant_count=len(ds_grants),
                    reasons=(),
                )
            )
            continue

        assert parsed.external is not None
        binding = parsed.external
        ds_id = str(ds.id)
        external_dataset_ids.add(ds_id)

        if ds.source_id != binding.source_id or source_obj is None:
            reasons.append("missing_or_mismatched_data_source")
        else:
            if source_obj.status != DataSourceStatus.ENABLED.value:
                reasons.append("data_source_disabled")
            if binding.table not in (source_obj.allowed_tables or []):
                reasons.append("table_not_in_source_whitelist")

        dangling_grants = [
            g
            for g in ds_grants
            if (g.grantee_type == ObjectGrantGranteeType.DEPARTMENT.value and g.grantee_id not in department_ids)
            or (g.grantee_type == ObjectGrantGranteeType.EMPLOYEE.value and g.grantee_id not in employee_ids)
        ]
        if dangling_grants:
            reasons.append("dangling_grant_grantee")

        if binding.person_related:
            category: DatasetCategory = "external_person_related"
            disposition: MigrationDisposition = (
                "blocked_pending_manual_review" if reasons else "keep_person_protected_external"
            )
        else:
            category = "external_department_domain"
            if not binding.department_id_column:
                reasons.append("missing_department_id_column")
            disposition = "blocked_pending_manual_review" if reasons else "derive_equivalent_department_scope"

        if disposition == "blocked_pending_manual_review":
            blocked_dataset_ids.add(ds_id)

        dataset_items.append(
            DatasetInventoryItem(
                dataset_id=ds_id,
                version=ds.version,
                kind=parsed.kind,
                category=category,
                disposition=disposition,
                source_id=str(binding.source_id),
                source_status=source_status,
                person_related=binding.person_related,
                has_department_column=bool(binding.department_id_column),
                has_employee_no_column=bool(binding.employee_no_column),
                grant_count=len(ds_grants),
                reasons=tuple(reasons),
            )
        )

    raw_canvases = (await db.scalars(sa.select(AnalysisCanvas).order_by(AnalysisCanvas.id))).all()
    canvas_items: list[CanvasInventoryItem] = []
    python_reconfirm_ids: list[str] = []
    for cv in raw_canvases:
        node_types = _extract_node_types(cv.definition)
        dep_ids = tuple(sorted(str(dep_id) for dep_id in cv.dataset_ids))
        has_python = "python" in node_types
        has_excel = "excel" in node_types
        blocked_deps = tuple(dep_id for dep_id in dep_ids if dep_id in blocked_dataset_ids)
        # 依赖外部业务表且含已签章 Python 节点时，迁移后血缘/范围模型变化须重新核对签章。
        requires_reconfirm = (
            has_python
            and bool(cv.confirmations)
            and any(dep_id in external_dataset_ids or dep_id in blocked_dataset_ids for dep_id in dep_ids)
        )
        if requires_reconfirm:
            python_reconfirm_ids.append(str(cv.id))
        canvas_items.append(
            CanvasInventoryItem(
                canvas_id=str(cv.id),
                version=cv.version,
                is_recipe=cv.is_recipe,
                node_count=len(node_types),
                has_temp_excel_node=has_excel,
                has_python_node=has_python,
                python_confirmation_count=len(cv.confirmations or {}),
                dependency_dataset_ids=dep_ids,
                requires_python_reconfirmation=requires_reconfirm,
                blocked_dependency_ids=blocked_deps,
            )
        )

    raw_drafts = (await db.scalars(sa.select(AnalysisDraft).order_by(AnalysisDraft.revision))).all()
    draft_items: list[DraftInventoryItem] = []
    for draft in raw_drafts:
        content = draft.content if isinstance(draft.content, dict) else {}
        raw_defn = content.get("definition")
        defn: dict[str, Any] = raw_defn if isinstance(raw_defn, dict) else {}
        node_types = _extract_node_types(defn)
        ds_versions = content.get("dataset_versions")
        version_keys = tuple(sorted(str(k) for k in ds_versions)) if isinstance(ds_versions, dict) else ()
        draft_items.append(
            DraftInventoryItem(
                revision=str(draft.revision),
                canvas_id=str(draft.canvas_id) if draft.canvas_id else None,
                has_temp_excel_node="excel" in node_types,
                dataset_version_keys=version_keys,
            )
        )

    summary = {
        "datasets_total": len(dataset_items),
        "datasets_builtin_employees": sum(1 for d in dataset_items if d.category == "builtin_employees"),
        "datasets_builtin_departments": sum(1 for d in dataset_items if d.category == "builtin_departments"),
        "datasets_external_person_related": sum(1 for d in dataset_items if d.category == "external_person_related"),
        "datasets_external_department_domain": sum(
            1 for d in dataset_items if d.category == "external_department_domain"
        ),
        "datasets_blocked_pending_manual_review": len(blocked_dataset_ids),
        "canvases_total": len(canvas_items),
        "canvases_with_temp_excel": sum(1 for c in canvas_items if c.has_temp_excel_node),
        "canvases_requiring_python_reconfirmation": len(python_reconfirm_ids),
        "drafts_total": len(draft_items),
        "drafts_with_temp_excel": sum(1 for d in draft_items if d.has_temp_excel_node),
        "grants_total": len(grant_entries),
        "grants_with_dangling_grantee": sum(1 for g in grant_entries if not g.grantee_exists),
    }

    return TenantAnalysisInventory(
        datasets=tuple(dataset_items),
        canvases=tuple(canvas_items),
        drafts=tuple(draft_items),
        grants=tuple(grant_entries),
        summary=summary,
        pending_manual_review_dataset_ids=tuple(sorted(blocked_dataset_ids)),
        python_reconfirmation_canvas_ids=tuple(sorted(python_reconfirm_ids)),
    )


def compare_permission_baseline(
    before: list[PermissionBaselineExpectation],
    after: list[PermissionBaselineExpectation],
) -> BaselineComparisonReport:
    """迁移前后权限矩阵与统计结果逐项比对：任何越权放宽、丢数或不可解释统计偏移均阻断交付。"""
    before_map = {(e.actor_id, e.dataset_id): e for e in before}
    after_map = {(e.actor_id, e.dataset_id): e for e in after}
    regressions: list[str] = []

    for key, exp in sorted(before_map.items()):
        actual = after_map.get(key)
        if actual is None:
            regressions.append(f"missing_after_entry:{key[0]}:{key[1]}")
            continue
        widened = actual.allowed_department_ids - exp.allowed_department_ids
        if widened:
            regressions.append(f"scope_widened:{key[0]}:{key[1]}:{','.join(sorted(widened))}")
        if actual.allowed_department_ids != exp.allowed_department_ids:
            regressions.append(f"scope_changed:{key[0]}:{key[1]}")
        if actual.visible_row_count != exp.visible_row_count:
            regressions.append(
                f"row_count_changed:{key[0]}:{key[1]}:{exp.visible_row_count}->{actual.visible_row_count}"
            )
        if abs(actual.total_measure_value - exp.total_measure_value) > 1e-6:
            regressions.append(
                f"measure_changed:{key[0]}:{key[1]}:{exp.total_measure_value}->{actual.total_measure_value}"
            )

    regressions.extend(
        f"unexpected_new_access:{key[0]}:{key[1]}" for key in sorted(after_map.keys() - before_map.keys())
    )

    return BaselineComparisonReport(passed=not regressions, regressions=tuple(regressions))
