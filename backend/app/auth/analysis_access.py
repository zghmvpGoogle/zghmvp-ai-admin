"""分析项目协作与五级数据授权统一判定与裁剪入口（P1-04 / #311，遵循 ADR 0024 第二节）。

底座模块：仅依赖 app.auth、app.db.tenant 与 Polars 向量化表达，严禁导入任何业务模块。
不注册为 AI 工具：分析项目成员、五级数据策略与行/列裁剪判定仅供服务端授权与执行链路调用。

核心不变量：
1. 拒绝优先（Deny-Overrides）：显式 deny 压过同层级或更宽的 allow，字段 deny 永久压降字段级别；
2. 范围未知一律拒绝：缺省永不授予全租户或整表可读，待人工核对（pending_manual_review）一律阻断；
3. 项目与独立分析隔离：项目内资产跨项目或跨到独立分析复用必须存在针对目标上下文的显式授权；
4. 字段策略在进入执行视图前物理生效（hide 物理剔除列、mask 向量化脱敏），无法通过改名/公式/导出绕过。
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final
from uuid import UUID

import polars as pl
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.authorization import TenantContext
from app.auth.field_policy import FieldPolicyLevel, cap_field_level, is_field_level_at_least
from app.auth.object_access import load_employee_department_sets
from app.db.tenant.analysis import (
    AnalysisDataset,
    AnalysisDatasetPolicy,
    AnalysisProject,
    AnalysisProjectMember,
    AnalysisProjectRole,
    AnalysisProjectStatus,
    DatasetModelAccessLevel,
    DatasetPolicyEffect,
    DatasetRowScopeMode,
    DatasetScopeMigrationStatus,
)
from app.db.tenant.departments import DepartmentClosure
from app.db.tenant.employees import Employee, EmployeeDepartment, EmployeeType
from app.db.tenant.object_grants import ObjectGrantGranteeType

ANALYSIS_OPERATIONS: Final[frozenset[str]] = frozenset({"read", "run", "edit", "combine", "code", "export", "share"})

MODEL_ACCESS_RANK: Final[Mapping[DatasetModelAccessLevel, int]] = {
    DatasetModelAccessLevel.NONE: 0,
    DatasetModelAccessLevel.SCHEMA: 1,
    DatasetModelAccessLevel.SUMMARY: 2,
    DatasetModelAccessLevel.SAMPLE: 3,
    DatasetModelAccessLevel.DETAIL: 4,
}

PROJECT_ROLE_RANK: Final[Mapping[AnalysisProjectRole, int]] = {
    AnalysisProjectRole.VIEWER: 1,
    AnalysisProjectRole.ANALYST: 2,
    AnalysisProjectRole.EDITOR: 3,
    AnalysisProjectRole.OWNER: 4,
}


@dataclass(frozen=True, slots=True)
class ProjectAccessResult:
    """运行者对单个分析项目的有效角色与能力。"""

    exists: bool
    archived: bool
    role: AnalysisProjectRole | None
    can_read: bool
    can_create_assets: bool
    can_edit_assets: bool
    can_run: bool
    can_manage_members: bool


@dataclass(frozen=True, slots=True)
class BusinessKeyFilter:
    """单个业务字段的等值白名单过滤条件（仅接受非空标量字符串集合）。"""

    column: str
    values: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class RowScopeFilterGroup:
    """一组 AND 关联的业务限行条件；多条 allow 策略之间取并集（OR）。"""

    filters: tuple[BusinessKeyFilter, ...]


@dataclass(frozen=True, slots=True)
class EffectiveAllowGrant:
    """单条命中且经 deny 压降后的 allow 授权项，严格绑定自身行范围、字段级别、操作与模型档位。"""

    row_scope_mode: DatasetRowScopeMode
    row_scope_group: RowScopeFilterGroup | None
    allowed_department_ids: frozenset[str] | None
    field_levels: Mapping[str, FieldPolicyLevel]
    allowed_operations: frozenset[str]
    model_access_level: DatasetModelAccessLevel


@dataclass(frozen=True, slots=True)
class EffectiveDatasetAccess:
    """五级授权统一判定结果（供数据集目录、图编译、取数与 AI 外发共同消费）。"""

    allowed: bool
    denied_reason: str | None
    uses_legacy_object_grants: bool
    row_scope_mode: DatasetRowScopeMode
    allowed_row_groups: tuple[RowScopeFilterGroup, ...]
    denied_row_groups: tuple[RowScopeFilterGroup, ...]
    department_column: str | None
    allowed_department_ids: frozenset[str] | None
    denied_department_ids: frozenset[str]
    field_levels: Mapping[str, FieldPolicyLevel]
    allowed_operations: frozenset[str]
    model_access_level: DatasetModelAccessLevel
    policy_grants: tuple[EffectiveAllowGrant, ...] = ()
    partially_hidden_columns: frozenset[str] = frozenset()

    @property
    def requires_department_domain(self) -> bool:
        return self.row_scope_mode is DatasetRowScopeMode.DEPARTMENT_DOMAIN

    @property
    def hidden_columns(self) -> frozenset[str]:
        return frozenset(col for col, lvl in self.field_levels.items() if lvl is FieldPolicyLevel.HIDE)

    @property
    def masked_columns(self) -> frozenset[str]:
        return frozenset(col for col, lvl in self.field_levels.items() if lvl is FieldPolicyLevel.MASK)

    @property
    def effective_grants(self) -> tuple[EffectiveAllowGrant, ...]:
        if self.policy_grants:
            return self.policy_grants
        if not self.allowed:
            return ()
        if self.row_scope_mode is DatasetRowScopeMode.BUSINESS_KEY:
            return tuple(
                EffectiveAllowGrant(
                    row_scope_mode=DatasetRowScopeMode.BUSINESS_KEY,
                    row_scope_group=grp,
                    allowed_department_ids=None,
                    field_levels=self.field_levels,
                    allowed_operations=self.allowed_operations,
                    model_access_level=self.model_access_level,
                )
                for grp in self.allowed_row_groups
            )
        return (
            EffectiveAllowGrant(
                row_scope_mode=self.row_scope_mode,
                row_scope_group=None,
                allowed_department_ids=self.allowed_department_ids,
                field_levels=self.field_levels,
                allowed_operations=self.allowed_operations,
                model_access_level=self.model_access_level,
            ),
        )


def parse_business_key_group(config: Mapping[str, Any]) -> RowScopeFilterGroup | None:
    """严格解析业务限行配置：支持单列 `{column, values}` 或多列 AND `{filters: [{column, values}]}`。"""
    raw_items: list[Any]
    if "filters" in config:
        candidate = config.get("filters")
        if not isinstance(candidate, list) or not candidate:
            return None
        raw_items = candidate
    elif "column" in config and "values" in config:
        raw_items = [{"column": config["column"], "values": config["values"]}]
    else:
        return None

    parsed: list[BusinessKeyFilter] = []
    for item in raw_items:
        if not isinstance(item, Mapping):
            return None
        col = item.get("column")
        vals = item.get("values")
        if not isinstance(col, str) or not col.strip() or not isinstance(vals, list) or not vals:
            return None
        clean_vals = tuple(sorted({str(v) for v in vals if v is not None and str(v) != ""}))
        if not clean_vals:
            return None
        parsed.append(BusinessKeyFilter(column=col.strip(), values=clean_vals))
    return RowScopeFilterGroup(filters=tuple(parsed)) if parsed else None


def _parse_field_level(raw: object) -> FieldPolicyLevel | None:
    if not isinstance(raw, str):
        return None
    try:
        return FieldPolicyLevel(raw)
    except ValueError:
        return None


def _parse_model_level(raw: object) -> DatasetModelAccessLevel:
    if isinstance(raw, str):
        try:
            return DatasetModelAccessLevel(raw)
        except ValueError:
            return DatasetModelAccessLevel.NONE
    return DatasetModelAccessLevel.NONE


def _subject_matches(
    grantee_type: str,
    grantee_id: UUID,
    include_descendants: bool,
    *,
    employee_id: UUID,
    direct_depts: set[UUID],
    ancestor_depts: set[UUID],
) -> bool:
    if grantee_type == ObjectGrantGranteeType.EMPLOYEE.value:
        return grantee_id == employee_id
    if grantee_type == ObjectGrantGranteeType.DEPARTMENT.value:
        return grantee_id in (ancestor_depts if include_descendants else direct_depts)
    return False


_EMPTY_PROJECT_ACCESS = ProjectAccessResult(
    exists=False,
    archived=False,
    role=None,
    can_read=False,
    can_create_assets=False,
    can_edit_assets=False,
    can_run=False,
    can_manage_members=False,
)


def _resolve_project_access(
    project: AnalysisProject | None,
    members: Sequence[AnalysisProjectMember],
    *,
    employee_id: UUID,
    direct_depts: set[UUID],
    ancestor_depts: set[UUID],
) -> ProjectAccessResult:
    if project is None:
        return _EMPTY_PROJECT_ACCESS
    archived = project.status == AnalysisProjectStatus.ARCHIVED.value

    best_role: AnalysisProjectRole | None = None
    if project.owner_employee_id == employee_id:
        best_role = AnalysisProjectRole.OWNER

    for member in members:
        if not _subject_matches(
            member.grantee_type,
            member.grantee_id,
            member.include_descendants,
            employee_id=employee_id,
            direct_depts=direct_depts,
            ancestor_depts=ancestor_depts,
        ):
            continue
        role = AnalysisProjectRole(member.role)
        if best_role is None or PROJECT_ROLE_RANK[role] > PROJECT_ROLE_RANK[best_role]:
            best_role = role

    if best_role is None:
        return ProjectAccessResult(
            exists=True,
            archived=archived,
            role=None,
            can_read=False,
            can_create_assets=False,
            can_edit_assets=False,
            can_run=False,
            can_manage_members=False,
        )

    writable = not archived
    return ProjectAccessResult(
        exists=True,
        archived=archived,
        role=best_role,
        can_read=True,
        can_create_assets=writable
        and best_role in {AnalysisProjectRole.OWNER, AnalysisProjectRole.EDITOR, AnalysisProjectRole.ANALYST},
        can_edit_assets=writable and best_role in {AnalysisProjectRole.OWNER, AnalysisProjectRole.EDITOR},
        can_run=best_role in {AnalysisProjectRole.OWNER, AnalysisProjectRole.EDITOR, AnalysisProjectRole.ANALYST},
        can_manage_members=writable and best_role is AnalysisProjectRole.OWNER,
    )


async def evaluate_projects_access(
    db: AsyncSession,
    *,
    ctx: TenantContext,
    project_ids: Iterable[UUID],
    department_sets: tuple[set[UUID], set[UUID]] | None = None,
) -> dict[UUID, ProjectAccessResult]:
    """批量判定当前运行者对多个分析项目的角色与操作边界（排障会话一律拒绝）。"""
    unique_ids = list(dict.fromkeys(project_ids))
    if not unique_ids:
        return {}
    if ctx.is_support_session:
        return dict.fromkeys(unique_ids, _EMPTY_PROJECT_ACCESS)

    projects = {
        row.id: row
        for row in (await db.scalars(select(AnalysisProject).where(AnalysisProject.id.in_(unique_ids)))).all()
    }
    if not projects:
        return dict.fromkeys(unique_ids, _EMPTY_PROJECT_ACCESS)

    direct_depts, ancestor_depts = (
        department_sets
        if department_sets is not None
        else await load_employee_department_sets(db, employee_id=ctx.employee_id)
    )
    members_rows = (
        await db.scalars(select(AnalysisProjectMember).where(AnalysisProjectMember.project_id.in_(list(projects))))
    ).all()
    members_by_project: dict[UUID, list[AnalysisProjectMember]] = {}
    for member in members_rows:
        members_by_project.setdefault(member.project_id, []).append(member)

    return {
        pid: _resolve_project_access(
            projects.get(pid),
            members_by_project.get(pid, ()),
            employee_id=ctx.employee_id,
            direct_depts=direct_depts,
            ancestor_depts=ancestor_depts,
        )
        for pid in unique_ids
    }


async def evaluate_project_access(
    db: AsyncSession,
    *,
    ctx: TenantContext,
    project_id: UUID,
) -> ProjectAccessResult:
    """判定当前运行者对指定分析项目的角色与操作边界（排障会话一律拒绝）。"""
    result = await evaluate_projects_access(db, ctx=ctx, project_ids=(project_id,))
    return result[project_id]


async def list_accessible_project_ids(
    db: AsyncSession,
    *,
    ctx: TenantContext,
    department_sets: tuple[set[UUID], set[UUID]] | None = None,
) -> set[UUID]:
    """查询当前运行者有可读成员身份的全部项目编号集合。"""
    if ctx.is_support_session:
        return set()
    direct_depts, ancestor_depts = (
        department_sets
        if department_sets is not None
        else await load_employee_department_sets(db, employee_id=ctx.employee_id)
    )
    owned = set(
        (await db.scalars(select(AnalysisProject.id).where(AnalysisProject.owner_employee_id == ctx.employee_id))).all()
    )
    clauses = [
        (AnalysisProjectMember.grantee_type == ObjectGrantGranteeType.EMPLOYEE.value)
        & (AnalysisProjectMember.grantee_id == ctx.employee_id)
    ]
    if direct_depts:
        clauses.append(
            (AnalysisProjectMember.grantee_type == ObjectGrantGranteeType.DEPARTMENT.value)
            & (AnalysisProjectMember.include_descendants.is_(False))
            & (AnalysisProjectMember.grantee_id.in_(direct_depts))
        )
    if ancestor_depts:
        clauses.append(
            (AnalysisProjectMember.grantee_type == ObjectGrantGranteeType.DEPARTMENT.value)
            & (AnalysisProjectMember.include_descendants.is_(True))
            & (AnalysisProjectMember.grantee_id.in_(ancestor_depts))
        )
    member_projects = set((await db.scalars(select(AnalysisProjectMember.project_id).where(or_(*clauses)))).all())
    return owned | member_projects


def evaluate_policies_in_memory(
    *,
    dataset_project_id: UUID | None,
    scope_migration_status: str,
    policies: Iterable[AnalysisDatasetPolicy],
    employee_id: UUID,
    direct_depts: set[UUID],
    ancestor_depts: set[UUID],
    target_project_id: UUID | None,
    required_operation: str,
    all_columns: Iterable[str],
    is_support_session: bool = False,
) -> EffectiveDatasetAccess:
    """纯函数核心五级授权判定器（拒绝优先、未知范围拒绝、跨项目防护、字段压降）。"""
    columns = tuple(all_columns)

    def _deny(reason: str) -> EffectiveDatasetAccess:
        return EffectiveDatasetAccess(
            allowed=False,
            denied_reason=reason,
            uses_legacy_object_grants=False,
            row_scope_mode=DatasetRowScopeMode.NONE,
            allowed_row_groups=(),
            denied_row_groups=(),
            department_column=None,
            allowed_department_ids=None,
            denied_department_ids=frozenset(),
            field_levels=dict.fromkeys(columns, FieldPolicyLevel.HIDE),
            allowed_operations=frozenset(),
            model_access_level=DatasetModelAccessLevel.NONE,
        )

    if is_support_session:
        return _deny("support_session_forbidden")

    if scope_migration_status == DatasetScopeMigrationStatus.PENDING_MANUAL_REVIEW.value:
        return _deny("pending_manual_review")

    policy_list = list(policies)
    # 独立旧数据集（无项目归属、无显式策略行、未处于存量等效/待核对态）沿用过渡期 object_grants 判定。
    # ADR 0024 与 ADR 0018 第 7 条：旧对象授权仅覆盖 read / run，严禁绕过导出显式授权。
    if (
        dataset_project_id is None
        and not policy_list
        and scope_migration_status == DatasetScopeMigrationStatus.NOT_APPLICABLE.value
    ):
        legacy_ops = frozenset({"read", "run"})
        if required_operation not in legacy_ops:
            return _deny("legacy_grant_export_forbidden" if required_operation == "export" else "operation_not_allowed")
        return EffectiveDatasetAccess(
            allowed=True,
            denied_reason=None,
            uses_legacy_object_grants=True,
            row_scope_mode=DatasetRowScopeMode.DEPARTMENT_DOMAIN,
            allowed_row_groups=(),
            denied_row_groups=(),
            department_column=None,
            allowed_department_ids=None,
            denied_department_ids=frozenset(),
            field_levels=dict.fromkeys(columns, FieldPolicyLevel.PLAIN),
            allowed_operations=legacy_ops,
            model_access_level=DatasetModelAccessLevel.SCHEMA,
        )

    # 筛选在目标上下文与当前主体下命中的策略：
    # - 跨项目防护：仅匹配 `policy.project_id == target_project_id` 或显式全局 `policy.project_id is None`；
    # - 若数据集归属项目 A，而 target_project_id 为项目 B 或独立分析 None，项目 A 内私有策略绝不泄漏。
    matched_allows: list[AnalysisDatasetPolicy] = []
    matched_denies: list[AnalysisDatasetPolicy] = []

    for policy in policy_list:
        scope_match = (policy.project_id is None) or (
            target_project_id is not None and policy.project_id == target_project_id
        )
        if not scope_match:
            continue
        if not _subject_matches(
            policy.grantee_type,
            policy.grantee_id,
            policy.include_descendants,
            employee_id=employee_id,
            direct_depts=direct_depts,
            ancestor_depts=ancestor_depts,
        ):
            continue
        if policy.effect == DatasetPolicyEffect.DENY.value:
            matched_denies.append(policy)
        elif policy.effect == DatasetPolicyEffect.ALLOW.value:
            matched_allows.append(policy)

    # 1. 拒绝优先（Deny-Overrides）
    denied_row_groups: list[RowScopeFilterGroup] = []
    denied_dept_ids: set[str] = set()
    denied_ops: set[str] = set()
    field_deny_caps: dict[str, FieldPolicyLevel] = {}
    model_deny_cap: DatasetModelAccessLevel | None = None

    for deny in matched_denies:
        ops = {op for op in (deny.allowed_operations or []) if op in ANALYSIS_OPERATIONS}
        mode = DatasetRowScopeMode(deny.row_scope_mode)
        if mode is DatasetRowScopeMode.ALL_ROWS:
            if not ops or required_operation in ops:
                return _deny("explicit_deny")
            denied_ops.update(ops)
        if mode is DatasetRowScopeMode.NONE and ops:
            denied_ops.update(ops)
        if mode is DatasetRowScopeMode.BUSINESS_KEY:
            grp = parse_business_key_group(deny.row_scope_config or {})
            if grp is None:
                # 拒绝策略行范围配置残缺时 fail-closed 整表拒绝。
                return _deny("invalid_deny_scope")
            denied_row_groups.append(grp)
        if mode is DatasetRowScopeMode.DEPARTMENT_DOMAIN:
            cfg = deny.row_scope_config or {}
            raw_ids = cfg.get("department_ids")
            if raw_ids is None:
                # 未指定具体部门列表的部门域拒绝按整域拒绝处理（fail-closed）。
                if not ops or required_operation in ops:
                    return _deny("explicit_deny")
                denied_ops.update(ops)
            elif isinstance(raw_ids, list):
                clean_ids = {str(v) for v in raw_ids if v is not None and str(v) != ""}
                if not clean_ids:
                    return _deny("invalid_deny_scope")
                denied_dept_ids.update(clean_ids)
            else:
                return _deny("invalid_deny_scope")
        for col, raw_level in (deny.field_policies or {}).items():
            lvl = _parse_field_level(raw_level)
            if lvl is None:
                lvl = FieldPolicyLevel.HIDE
            prev = field_deny_caps.get(col)
            field_deny_caps[col] = lvl if prev is None else cap_field_level(prev, lvl)
        deny_model_lvl = _parse_model_level(deny.model_access_level)
        if (
            deny_model_lvl is not DatasetModelAccessLevel.DETAIL
            and deny.model_access_level
            and (model_deny_cap is None or MODEL_ACCESS_RANK[deny_model_lvl] < MODEL_ACCESS_RANK[model_deny_cap])
        ):
            model_deny_cap = deny_model_lvl

    if required_operation in denied_ops:
        return _deny("operation_denied")

    # 2. 逐条构造命中且经 deny 压降后的 allow 授权项，严格保持单条授权的行、列、操作与模型档位绑定
    all_mentioned_cols = set(columns)
    for policy in (*matched_allows, *matched_denies):
        all_mentioned_cols.update((policy.field_policies or {}).keys())
    sorted_cols = tuple(sorted(all_mentioned_cols))

    grants: list[EffectiveAllowGrant] = []
    dept_columns: set[str] = set()
    for allow in matched_allows:
        ops = {op for op in (allow.allowed_operations or []) if op in ANALYSIS_OPERATIONS} - denied_ops
        if required_operation not in ops:
            continue
        mode = DatasetRowScopeMode(allow.row_scope_mode)
        if mode is DatasetRowScopeMode.NONE:
            continue
        grp: RowScopeFilterGroup | None = None
        grant_dept_ids: frozenset[str] | None = None
        if mode is DatasetRowScopeMode.BUSINESS_KEY:
            grp = parse_business_key_group(allow.row_scope_config or {})
            if grp is None:
                continue
        elif mode is DatasetRowScopeMode.DEPARTMENT_DOMAIN:
            cfg = allow.row_scope_config or {}
            col = cfg.get("column")
            if isinstance(col, str) and col.strip():
                dept_columns.add(col.strip())
            raw_ids = cfg.get("department_ids")
            if isinstance(raw_ids, list) and raw_ids:
                clean_depts = frozenset(str(v) for v in raw_ids if v is not None and str(v) != "")
                if not clean_depts:
                    continue
                grant_dept_ids = clean_depts

        raw_map = allow.field_policies or {}
        grant_fields: dict[str, FieldPolicyLevel] = {}
        for col in sorted_cols:
            if col in raw_map:
                parsed_lvl = _parse_field_level(raw_map[col])
                lvl = parsed_lvl if parsed_lvl is not None else FieldPolicyLevel.HIDE
            else:
                lvl = FieldPolicyLevel.PLAIN
            if col in field_deny_caps:
                lvl = cap_field_level(lvl, field_deny_caps[col])
            grant_fields[col] = lvl

        grant_model = _parse_model_level(allow.model_access_level)
        if model_deny_cap is not None and MODEL_ACCESS_RANK[model_deny_cap] < MODEL_ACCESS_RANK[grant_model]:
            grant_model = model_deny_cap

        grants.append(
            EffectiveAllowGrant(
                row_scope_mode=mode,
                row_scope_group=grp,
                allowed_department_ids=grant_dept_ids,
                field_levels=grant_fields,
                allowed_operations=frozenset(ops),
                model_access_level=grant_model,
            )
        )

    if not grants:
        return _deny("no_matching_policy")

    return _assemble_effective_access(
        grants=grants,
        columns=sorted_cols,
        dept_columns=dept_columns,
        denied_row_groups=tuple(denied_row_groups),
        denied_department_ids=frozenset(denied_dept_ids),
    )


def _group_covered_by_groups(
    target: RowScopeFilterGroup,
    candidates: Sequence[RowScopeFilterGroup],
) -> bool:
    """保守判定候选业务限行组并集是否完整覆盖目标组（支持单组覆盖与单列值并集拆分，无法证明则返 False）。"""
    if not candidates:
        return False
    target_map: dict[str, frozenset[str]] = {flt.column: frozenset(flt.values) for flt in target.filters}
    cand_maps: list[dict[str, frozenset[str]]] = [
        {flt.column: frozenset(flt.values) for flt in grp.filters} for grp in candidates
    ]

    def _single_covers(t_map: Mapping[str, frozenset[str]]) -> bool:
        return any(all(col in t_map and t_map[col] <= vals for col, vals in c_map.items()) for c_map in cand_maps)

    if _single_covers(target_map):
        return True

    # 对目标中的单列逐值拆分覆盖校验（如 city=A 与 city=B 共同覆盖 city in {A, B}）
    for split_col, split_vals in target_map.items():
        if len(split_vals) <= 1 or len(split_vals) > 64:
            continue
        if all(_single_covers({**target_map, split_col: frozenset((val,))}) for val in split_vals):
            return True
    return False


def _grants_cover_grant(
    candidates: Sequence[EffectiveAllowGrant],
    target: EffectiveAllowGrant,
) -> bool:
    """保守判定候选授权集合的行范围并集是否完整覆盖目标授权项的行范围。"""
    if not candidates:
        return False
    if any(c.row_scope_mode is DatasetRowScopeMode.ALL_ROWS for c in candidates):
        return True
    if target.row_scope_mode is DatasetRowScopeMode.ALL_ROWS:
        return False
    if target.row_scope_mode is DatasetRowScopeMode.BUSINESS_KEY:
        if target.row_scope_group is None:
            return False
        cand_groups = [
            c.row_scope_group
            for c in candidates
            if c.row_scope_mode is DatasetRowScopeMode.BUSINESS_KEY and c.row_scope_group is not None
        ]
        return _group_covered_by_groups(target.row_scope_group, cand_groups)
    if target.row_scope_mode is DatasetRowScopeMode.DEPARTMENT_DOMAIN:
        dept_cands = [c for c in candidates if c.row_scope_mode is DatasetRowScopeMode.DEPARTMENT_DOMAIN]
        if not dept_cands:
            return False
        if any(c.allowed_department_ids is None for c in dept_cands):
            return True
        if target.allowed_department_ids is None:
            return False
        covered_depts: set[str] = set()
        for c in dept_cands:
            if c.allowed_department_ids is not None:
                covered_depts.update(c.allowed_department_ids)
        return target.allowed_department_ids <= covered_depts
    return False


def _grants_cover_all(
    candidates: Sequence[EffectiveAllowGrant],
    targets: Sequence[EffectiveAllowGrant],
) -> bool:
    return all(_grants_cover_grant(candidates, target) for target in targets)


def _grants_cover_grant_with_fields(
    candidates: Sequence[EffectiveAllowGrant],
    target: EffectiveAllowGrant,
) -> bool:
    """保守判定候选授权集合在每一条贡献行与每一个可见字段等级上均覆盖目标授权项。"""
    if not _grants_cover_grant(candidates, target):
        return False
    for col, target_lvl in target.field_levels.items():
        if target_lvl is FieldPolicyLevel.HIDE:
            continue
        col_covering = [
            cg
            for cg in candidates
            if is_field_level_at_least(cg.field_levels.get(col, FieldPolicyLevel.HIDE), target_lvl)
        ]
        if not _grants_cover_grant(col_covering, target):
            return False
    return True


def _grants_cover_all_with_fields(
    candidates: Sequence[EffectiveAllowGrant],
    targets: Sequence[EffectiveAllowGrant],
) -> bool:
    return all(_grants_cover_grant_with_fields(candidates, target) for target in targets)


def _intersect_row_groups(a: RowScopeFilterGroup, b: RowScopeFilterGroup) -> RowScopeFilterGroup | None:
    """计算两组 AND 业务限行条件的精确交集；任意列交集为空返回 None。"""
    map_a: dict[str, frozenset[str]] = {flt.column: frozenset(flt.values) for flt in a.filters}
    map_b: dict[str, frozenset[str]] = {flt.column: frozenset(flt.values) for flt in b.filters}
    merged: list[BusinessKeyFilter] = []
    for col in sorted(set(map_a) | set(map_b)):
        if col in map_a and col in map_b:
            common = map_a[col] & map_b[col]
            if not common:
                return None
            vals = tuple(sorted(common))
        else:
            vals = tuple(sorted(map_a[col] if col in map_a else map_b[col]))
        merged.append(BusinessKeyFilter(column=col, values=vals))
    return RowScopeFilterGroup(filters=tuple(merged)) if merged else None


def _assemble_effective_access(
    *,
    grants: Sequence[EffectiveAllowGrant],
    columns: Sequence[str],
    dept_columns: set[str],
    denied_row_groups: tuple[RowScopeFilterGroup, ...],
    denied_department_ids: frozenset[str],
) -> EffectiveDatasetAccess:
    """由逐条绑定授权项汇总最终 EffectiveDatasetAccess：严禁跨行范围拉宽操作、字段或模型档位。"""
    col_tuple = tuple(columns)

    def _deny_assembled(reason: str) -> EffectiveDatasetAccess:
        return EffectiveDatasetAccess(
            allowed=False,
            denied_reason=reason,
            uses_legacy_object_grants=False,
            row_scope_mode=DatasetRowScopeMode.NONE,
            allowed_row_groups=(),
            denied_row_groups=(),
            department_column=None,
            allowed_department_ids=None,
            denied_department_ids=frozenset(),
            field_levels=dict.fromkeys(col_tuple, FieldPolicyLevel.HIDE),
            allowed_operations=frozenset(),
            model_access_level=DatasetModelAccessLevel.NONE,
        )

    if not grants:
        return _deny_assembled("no_matching_policy")

    has_all_rows = any(g.row_scope_mode is DatasetRowScopeMode.ALL_ROWS for g in grants)
    has_bk = any(g.row_scope_mode is DatasetRowScopeMode.BUSINESS_KEY for g in grants)
    has_dept_domain = any(g.row_scope_mode is DatasetRowScopeMode.DEPARTMENT_DOMAIN for g in grants)
    if has_bk and has_dept_domain:
        # 同一主体同时具备业务键与部门域策略时拒绝静默降宽，要求显式统一口径。
        return _deny_assembled("mixed_row_scope_modes")
    if len(dept_columns) > 1:
        return _deny_assembled("ambiguous_department_column")

    allowed_groups = tuple(
        g.row_scope_group
        for g in grants
        if g.row_scope_mode is DatasetRowScopeMode.BUSINESS_KEY and g.row_scope_group is not None
    )
    explicit_dept_ids: frozenset[str] | None = None
    if has_dept_domain:
        has_unbounded_dept = any(
            g.row_scope_mode is DatasetRowScopeMode.DEPARTMENT_DOMAIN and g.allowed_department_ids is None
            for g in grants
        )
        if not has_unbounded_dept:
            union_depts: set[str] = set()
            for g in grants:
                if g.row_scope_mode is DatasetRowScopeMode.DEPARTMENT_DOMAIN and g.allowed_department_ids is not None:
                    union_depts.update(g.allowed_department_ids)
            explicit_dept_ids = frozenset(union_depts)

    if has_all_rows:
        final_mode = DatasetRowScopeMode.ALL_ROWS
    elif allowed_groups:
        final_mode = DatasetRowScopeMode.BUSINESS_KEY
    elif has_dept_domain:
        final_mode = DatasetRowScopeMode.DEPARTMENT_DOMAIN
    else:
        return _deny_assembled("unknown_row_scope")

    # 操作授权仅在所有实际贡献行及其可见字段等级均获准该操作时生效
    # （防止跨策略把隐藏/脱敏列的 code/combine 借用到同行的明文列）
    effective_ops = frozenset(
        op
        for op in ANALYSIS_OPERATIONS
        if _grants_cover_all_with_fields([g for g in grants if op in g.allowed_operations], grants)
    )

    # 模型访问档位取覆盖全部贡献行及可见字段等级的最高档位
    # （例如宽授权隐藏 price + 个人华东明文 none -> 合并结果必须为 none）
    best_model = DatasetModelAccessLevel.NONE
    for candidate_lvl in (
        DatasetModelAccessLevel.DETAIL,
        DatasetModelAccessLevel.SAMPLE,
        DatasetModelAccessLevel.SUMMARY,
        DatasetModelAccessLevel.SCHEMA,
    ):
        covering = [g for g in grants if MODEL_ACCESS_RANK[g.model_access_level] >= MODEL_ACCESS_RANK[candidate_lvl]]
        if _grants_cover_all_with_fields(covering, grants):
            best_model = candidate_lvl
            break

    # 字段目录级别：
    # - 全部贡献授权均为 hide -> 物理剔除列（HIDE）；
    # - 任一贡献授权为 mask（且非全 hide）-> 列转为受控脱敏字符串（MASK，度量降为维度）；
    # - 否则为 PLAIN；若部分行 hide 且部分行 plain/mask，记入 partially_hidden_columns 并按行置空隐藏行。
    merged_fields: dict[str, FieldPolicyLevel] = {}
    partially_hidden: set[str] = set()
    for col in col_tuple:
        levels = [g.field_levels.get(col, FieldPolicyLevel.PLAIN) for g in grants]
        if all(lvl is FieldPolicyLevel.HIDE for lvl in levels):
            merged_fields[col] = FieldPolicyLevel.HIDE
        elif any(lvl is FieldPolicyLevel.MASK for lvl in levels):
            merged_fields[col] = FieldPolicyLevel.MASK
            if any(lvl is FieldPolicyLevel.HIDE for lvl in levels):
                partially_hidden.add(col)
        else:
            merged_fields[col] = FieldPolicyLevel.PLAIN
            if any(lvl is FieldPolicyLevel.HIDE for lvl in levels):
                partially_hidden.add(col)

    return EffectiveDatasetAccess(
        allowed=True,
        denied_reason=None,
        uses_legacy_object_grants=False,
        row_scope_mode=final_mode,
        allowed_row_groups=allowed_groups,
        denied_row_groups=denied_row_groups,
        department_column=next(iter(dept_columns), None),
        allowed_department_ids=explicit_dept_ids,
        denied_department_ids=denied_department_ids,
        field_levels=merged_fields,
        allowed_operations=effective_ops,
        model_access_level=best_model,
        policy_grants=tuple(grants),
        partially_hidden_columns=frozenset(partially_hidden),
    )


def intersect_dataset_access(
    left: EffectiveDatasetAccess,
    right: EffectiveDatasetAccess,
    *,
    satisfied_operations: frozenset[str] = frozenset(),
) -> EffectiveDatasetAccess:
    """计算两份有效授权（如 run 与 export）的逐行、逐列、逐操作精确交集；不相交或口径冲突一律拒绝。"""
    all_cols = tuple(sorted(set(left.field_levels) | set(right.field_levels)))

    def _deny_inter(reason: str) -> EffectiveDatasetAccess:
        return EffectiveDatasetAccess(
            allowed=False,
            denied_reason=reason,
            uses_legacy_object_grants=False,
            row_scope_mode=DatasetRowScopeMode.NONE,
            allowed_row_groups=(),
            denied_row_groups=(),
            department_column=None,
            allowed_department_ids=None,
            denied_department_ids=frozenset(),
            field_levels=dict.fromkeys(all_cols, FieldPolicyLevel.HIDE),
            allowed_operations=frozenset(),
            model_access_level=DatasetModelAccessLevel.NONE,
        )

    if not left.allowed:
        return _deny_inter(left.denied_reason or "access_denied")
    if not right.allowed:
        return _deny_inter(right.denied_reason or "access_denied")
    if left.uses_legacy_object_grants or right.uses_legacy_object_grants:
        return _deny_inter("legacy_grant_intersection_unsupported")

    dept_columns = {c for c in (left.department_column, right.department_column) if c}
    if len(dept_columns) > 1:
        return _deny_inter("ambiguous_department_column")

    intersected_grants: list[EffectiveAllowGrant] = []
    for ga in left.effective_grants:
        for gb in right.effective_grants:
            mode: DatasetRowScopeMode
            grp: RowScopeFilterGroup | None = None
            dept_ids: frozenset[str] | None = None
            if ga.row_scope_mode is DatasetRowScopeMode.ALL_ROWS:
                mode = gb.row_scope_mode
                grp = gb.row_scope_group
                dept_ids = gb.allowed_department_ids
            elif gb.row_scope_mode is DatasetRowScopeMode.ALL_ROWS:
                mode = ga.row_scope_mode
                grp = ga.row_scope_group
                dept_ids = ga.allowed_department_ids
            elif (
                ga.row_scope_mode is DatasetRowScopeMode.BUSINESS_KEY
                and gb.row_scope_mode is DatasetRowScopeMode.BUSINESS_KEY
            ):
                if ga.row_scope_group is None or gb.row_scope_group is None:
                    continue
                inter_grp = _intersect_row_groups(ga.row_scope_group, gb.row_scope_group)
                if inter_grp is None:
                    continue
                mode = DatasetRowScopeMode.BUSINESS_KEY
                grp = inter_grp
            elif (
                ga.row_scope_mode is DatasetRowScopeMode.DEPARTMENT_DOMAIN
                and gb.row_scope_mode is DatasetRowScopeMode.DEPARTMENT_DOMAIN
            ):
                mode = DatasetRowScopeMode.DEPARTMENT_DOMAIN
                if ga.allowed_department_ids is None:
                    dept_ids = gb.allowed_department_ids
                elif gb.allowed_department_ids is None:
                    dept_ids = ga.allowed_department_ids
                else:
                    common_depts = ga.allowed_department_ids & gb.allowed_department_ids
                    if not common_depts:
                        continue
                    dept_ids = common_depts
            else:
                return _deny_inter("mixed_row_scope_modes")

            inter_fields = {
                col: cap_field_level(
                    ga.field_levels.get(col, FieldPolicyLevel.PLAIN),
                    gb.field_levels.get(col, FieldPolicyLevel.PLAIN),
                )
                for col in all_cols
            }
            inter_ops = (ga.allowed_operations & gb.allowed_operations) | satisfied_operations
            inter_model = (
                ga.model_access_level
                if MODEL_ACCESS_RANK[ga.model_access_level] <= MODEL_ACCESS_RANK[gb.model_access_level]
                else gb.model_access_level
            )
            intersected_grants.append(
                EffectiveAllowGrant(
                    row_scope_mode=mode,
                    row_scope_group=grp,
                    allowed_department_ids=dept_ids,
                    field_levels=inter_fields,
                    allowed_operations=frozenset(inter_ops),
                    model_access_level=inter_model,
                )
            )

    if not intersected_grants:
        return _deny_inter("export_run_scope_disjoint")

    merged_denied_groups = tuple(dict.fromkeys((*left.denied_row_groups, *right.denied_row_groups)))
    merged_denied_depts = left.denied_department_ids | right.denied_department_ids
    return _assemble_effective_access(
        grants=intersected_grants,
        columns=all_cols,
        dept_columns=dept_columns,
        denied_row_groups=merged_denied_groups,
        denied_department_ids=merged_denied_depts,
    )


def access_covers_baseline(
    current: EffectiveDatasetAccess,
    baseline: EffectiveDatasetAccess,
) -> bool:
    """保守判定 current 是否在每一条允许行与每一个可见字段上均覆盖 baseline（用于 code/export 复核）。"""
    if not current.allowed:
        return False
    if not baseline.allowed:
        return True
    if not (current.denied_department_ids <= baseline.denied_department_ids):
        return False
    for cur_deny in current.denied_row_groups:
        if not _group_covered_by_groups(cur_deny, baseline.denied_row_groups):
            return False

    cur_grants = current.effective_grants
    base_grants = baseline.effective_grants
    if not cur_grants or not base_grants:
        return False
    return _grants_cover_all_with_fields(cur_grants, base_grants)


async def load_dataset_policies_map(
    db: AsyncSession,
    *,
    dataset_ids: Iterable[UUID],
) -> dict[UUID, list[AnalysisDatasetPolicy]]:
    """按数据集编号批量加载全部五级策略行，供列表与多源依赖批评估复用。"""
    unique_ids = list(dict.fromkeys(dataset_ids))
    if not unique_ids:
        return {}
    rows = (
        await db.scalars(select(AnalysisDatasetPolicy).where(AnalysisDatasetPolicy.dataset_id.in_(unique_ids)))
    ).all()
    grouped: dict[UUID, list[AnalysisDatasetPolicy]] = {did: [] for did in unique_ids}
    for row in rows:
        grouped[row.dataset_id].append(row)
    return grouped


async def evaluate_dataset_access(
    db: AsyncSession,
    *,
    ctx: TenantContext,
    dataset: AnalysisDataset,
    target_project_id: UUID | None = None,
    required_operation: str = "read",
    all_columns: Iterable[str] = (),
    department_sets: tuple[set[UUID], set[UUID]] | None = None,
    prefetched_policies: Sequence[AnalysisDatasetPolicy] | None = None,
) -> EffectiveDatasetAccess:
    """从数据库读取五级策略与部门闭包并执行统一判定。"""
    if ctx.is_support_session:
        return evaluate_policies_in_memory(
            dataset_project_id=dataset.project_id,
            scope_migration_status=dataset.scope_migration_status,
            policies=(),
            employee_id=ctx.employee_id,
            direct_depts=set(),
            ancestor_depts=set(),
            target_project_id=target_project_id,
            required_operation=required_operation,
            all_columns=all_columns,
            is_support_session=True,
        )

    policies = (
        prefetched_policies
        if prefetched_policies is not None
        else (
            await db.scalars(select(AnalysisDatasetPolicy).where(AnalysisDatasetPolicy.dataset_id == dataset.id))
        ).all()
    )
    direct_depts, ancestor_depts = (
        department_sets
        if department_sets is not None
        else await load_employee_department_sets(db, employee_id=ctx.employee_id)
    )
    return evaluate_policies_in_memory(
        dataset_project_id=dataset.project_id,
        scope_migration_status=dataset.scope_migration_status,
        policies=policies,
        employee_id=ctx.employee_id,
        direct_depts=direct_depts,
        ancestor_depts=ancestor_depts,
        target_project_id=target_project_id,
        required_operation=required_operation,
        all_columns=all_columns,
        is_support_session=False,
    )


def _group_expr(group: RowScopeFilterGroup, available_columns: set[str]) -> pl.Expr:
    expr: pl.Expr | None = None
    for cond in group.filters:
        if cond.column not in available_columns:
            raise ValueError(f"业务限行字段不存在：{cond.column}")
        clause = pl.col(cond.column).cast(pl.String).is_in(list(cond.values))
        expr = clause if expr is None else (expr & clause)
    if expr is None:
        raise ValueError("业务限行条件不能为空")
    return expr


def _mask_column_expr(column: str, dtype: pl.DataType) -> pl.Expr:
    """纯 Polars 向量化字段脱敏表达式（不逐行循环、绝不暴露原值）。"""
    text_col = pl.col(column).cast(pl.String)
    length = text_col.str.len_chars()
    masked = (
        pl.when(text_col.is_null())
        .then(pl.lit(None, dtype=pl.String))
        .when(length >= 8)
        .then(text_col.str.slice(0, 3) + pl.lit("****") + text_col.str.slice(-4, 4))
        .when(length >= 3)
        .then(text_col.str.slice(0, 1) + pl.lit("***") + text_col.str.slice(-1, 1))
        .otherwise(pl.lit("***"))
    )
    # 数值列脱敏后返回受控字符串，防止明文数值泄露。
    _ = dtype
    return masked.alias(column)


def _grant_row_expr(
    grant: EffectiveAllowGrant,
    *,
    available: set[str],
    department_column: str | None,
    allowed_department_ids: frozenset[str] | None,
    denied_department_ids: frozenset[str],
) -> pl.Expr:
    if grant.row_scope_mode is DatasetRowScopeMode.ALL_ROWS:
        return pl.lit(True)
    if grant.row_scope_mode is DatasetRowScopeMode.BUSINESS_KEY:
        if grant.row_scope_group is None:
            raise ValueError("业务限行模式缺少允许条件")
        return _group_expr(grant.row_scope_group, available).fill_null(False)
    if grant.row_scope_mode is DatasetRowScopeMode.DEPARTMENT_DOMAIN:
        if not department_column or department_column not in available:
            raise ValueError("部门域限行缺少有效部门映射列")
        effective_depts = allowed_department_ids if allowed_department_ids is not None else frozenset()
        if grant.allowed_department_ids is not None:
            effective_depts = effective_depts & grant.allowed_department_ids
        if denied_department_ids:
            effective_depts = effective_depts - denied_department_ids
        return pl.col(department_column).cast(pl.String).is_in(list(effective_depts)).fill_null(False)
    raise ValueError("未知行级范围，拒绝读取")


def _or_exprs(exprs: Sequence[pl.Expr]) -> pl.Expr:
    combined = exprs[0]
    for item in exprs[1:]:
        combined = combined | item
    return combined


def apply_dataset_row_and_field_policy_lazy(
    lazy: pl.LazyFrame,
    access: EffectiveDatasetAccess,
    *,
    allowed_department_ids: frozenset[str] | None = None,
    department_id_column: str | None = None,
    preserve_internal_columns: Iterable[str] = (),
) -> pl.LazyFrame:
    """在 Polars LazyFrame 上向量化构建行级范围裁剪与逐行绑定字段级 hide/mask 策略（零物化，供外存/流式执行）。"""
    if not access.allowed:
        raise ValueError(f"数据集访问被拒绝：{access.denied_reason or 'denied'}")
    if access.row_scope_mode is DatasetRowScopeMode.NONE:
        raise ValueError("未知行级范围，拒绝读取")

    schema = lazy.collect_schema()
    columns = list(schema.names())
    available = set(columns)
    dept_col = access.department_column or department_id_column
    grants = access.effective_grants
    if not grants:
        raise ValueError("缺少有效授权条目，拒绝读取")

    # 1. 行级允许范围（逐条授权并集；非 all_rows 时严格过滤）
    grant_exprs = [
        _grant_row_expr(
            grant,
            available=available,
            department_column=dept_col,
            allowed_department_ids=allowed_department_ids,
            denied_department_ids=access.denied_department_ids,
        )
        for grant in grants
    ]
    if access.row_scope_mode is not DatasetRowScopeMode.ALL_ROWS:
        lazy = lazy.filter(_or_exprs(grant_exprs))

    # 2. 行级拒绝排除（拒绝优先：支持业务键拒绝与部门域拒绝）
    if access.denied_department_ids and access.row_scope_mode is not DatasetRowScopeMode.DEPARTMENT_DOMAIN:
        if not dept_col or dept_col not in available:
            raise ValueError("部门域拒绝策略缺少有效部门映射列")
        lazy = lazy.filter(~pl.col(dept_col).cast(pl.String).is_in(list(access.denied_department_ids)).fill_null(False))
    for deny_grp in access.denied_row_groups:
        d_expr = _group_expr(deny_grp, available)
        lazy = lazy.filter(~d_expr.fill_null(False))

    # 3. 按每条授权绑定逐行应用字段级 plain / mask / hide：
    #    全部列在同一 with_columns 中基于原始值计算，再物理 drop 全隐藏列
    protected_internals = set(preserve_internal_columns)
    col_exprs: list[pl.Expr] = []
    hide_cols: list[str] = []
    for col in columns:
        if col in protected_internals:
            continue
        col_levels = [g.field_levels.get(col, FieldPolicyLevel.PLAIN) for g in grants]
        distinct = set(col_levels)
        if distinct == {FieldPolicyLevel.HIDE}:
            hide_cols.append(col)
            continue
        if distinct == {FieldPolicyLevel.PLAIN}:
            continue
        if distinct == {FieldPolicyLevel.MASK}:
            col_exprs.append(_mask_column_expr(col, schema[col]))
            continue

        plain_exprs = [grant_exprs[i] for i, lvl in enumerate(col_levels) if lvl is FieldPolicyLevel.PLAIN]
        mask_exprs_for_col = [grant_exprs[i] for i, lvl in enumerate(col_levels) if lvl is FieldPolicyLevel.MASK]
        if plain_exprs and not mask_exprs_for_col:
            # 部分行明文、部分行隐藏：保留原始数值/文本类型，隐藏行严格置空（null），杜绝跨区泄露原值
            col_exprs.append(
                pl.when(_or_exprs(plain_exprs)).then(pl.col(col)).otherwise(pl.lit(None, dtype=schema[col])).alias(col)
            )
        elif mask_exprs_for_col and not plain_exprs:
            col_exprs.append(
                pl.when(_or_exprs(mask_exprs_for_col))
                .then(_mask_column_expr(col, schema[col]))
                .otherwise(pl.lit(None, dtype=pl.String))
                .alias(col)
            )
        else:
            # 同时含明文行与脱敏行（可兼含隐藏行）：统一转为受控字符串，按行判定明文/脱敏/置空
            col_exprs.append(
                pl.when(_or_exprs(plain_exprs))
                .then(pl.col(col).cast(pl.String))
                .when(_or_exprs(mask_exprs_for_col))
                .then(_mask_column_expr(col, schema[col]))
                .otherwise(pl.lit(None, dtype=pl.String))
                .alias(col)
            )

    if col_exprs:
        lazy = lazy.with_columns(col_exprs)
    if hide_cols:
        lazy = lazy.drop(hide_cols)

    return lazy


def apply_dataset_row_and_field_policy(
    frame: pl.DataFrame,
    access: EffectiveDatasetAccess,
    *,
    allowed_department_ids: frozenset[str] | None = None,
    department_id_column: str | None = None,
    preserve_internal_columns: Iterable[str] = (),
) -> pl.DataFrame:
    """使用纯 Polars 向量化表达式执行行级范围裁剪与逐行绑定字段级 hide/mask 策略（严禁跨授权拉宽字段）。"""
    return apply_dataset_row_and_field_policy_lazy(
        frame.lazy(),
        access,
        allowed_department_ids=allowed_department_ids,
        department_id_column=department_id_column,
        preserve_internal_columns=preserve_internal_columns,
    ).collect()


async def expand_department_member_employee_ids(
    db: AsyncSession,
    *,
    direct_dept_ids: Iterable[UUID],
    subtree_root_ids: Iterable[UUID],
) -> set[UUID]:
    """按部门闭包展开直接授权部门与含下级部门下的活跃成员员工编号集合（主部门 + 兼职部门）。"""
    expanded_depts: set[UUID] = set(direct_dept_ids)
    roots = set(subtree_root_ids)
    if roots:
        descendants = (
            await db.scalars(select(DepartmentClosure.descendant_id).where(DepartmentClosure.ancestor_id.in_(roots)))
        ).all()
        expanded_depts.update(descendants)
    if not expanded_depts:
        return set()
    primary_emps = (
        await db.scalars(
            select(Employee.id).where(
                Employee.employee_type == EmployeeType.MEMBER.value,
                Employee.primary_department_id.in_(expanded_depts),
            )
        )
    ).all()
    part_time_emps = (
        await db.scalars(
            select(EmployeeDepartment.employee_id).where(EmployeeDepartment.department_id.in_(expanded_depts))
        )
    ).all()
    return set(primary_emps) | set(part_time_emps)


__all__ = [
    "ANALYSIS_OPERATIONS",
    "MODEL_ACCESS_RANK",
    "PROJECT_ROLE_RANK",
    "BusinessKeyFilter",
    "EffectiveAllowGrant",
    "EffectiveDatasetAccess",
    "ProjectAccessResult",
    "RowScopeFilterGroup",
    "access_covers_baseline",
    "apply_dataset_row_and_field_policy",
    "apply_dataset_row_and_field_policy_lazy",
    "evaluate_dataset_access",
    "evaluate_policies_in_memory",
    "evaluate_project_access",
    "evaluate_projects_access",
    "expand_department_member_employee_ids",
    "intersect_dataset_access",
    "list_accessible_project_ids",
    "load_dataset_policies_map",
    "parse_business_key_group",
]
