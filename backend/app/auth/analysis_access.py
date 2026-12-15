"""分析项目协作与五级数据授权统一判定与裁剪入口（P1-04 / #311，遵循 ADR 0024 第二节）。

底座模块：仅依赖 app.auth、app.db.tenant 与 Polars 向量化表达，严禁导入任何业务模块。
不注册为 AI 工具：分析项目成员、五级数据策略与行/列裁剪判定仅供服务端授权与执行链路调用。

核心不变量：
1. 拒绝优先（Deny-Overrides）：显式 deny 压过同层级或更宽的 allow，字段 deny 永久压降字段级别；
2. 范围未知一律拒绝：缺省永不授予全租户或整表可读，待人工核对（pending_manual_review）一律阻断；
3. 项目与独立分析隔离：项目内资产跨项目或跨到独立分析复用必须存在针对目标上下文的显式授权；
4. 字段策略在进入执行视图前物理生效（hide 物理剔除列、mask 向量化脱敏），无法通过改名/公式/导出绕过。
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Final
from uuid import UUID

import polars as pl
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.authorization import TenantContext
from app.auth.field_policy import FieldPolicyLevel, cap_field_level, widest_field_level
from app.auth.object_access import _load_employee_department_sets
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

    @property
    def requires_department_domain(self) -> bool:
        return self.row_scope_mode is DatasetRowScopeMode.DEPARTMENT_DOMAIN

    @property
    def hidden_columns(self) -> frozenset[str]:
        return frozenset(col for col, lvl in self.field_levels.items() if lvl is FieldPolicyLevel.HIDE)

    @property
    def masked_columns(self) -> frozenset[str]:
        return frozenset(col for col, lvl in self.field_levels.items() if lvl is FieldPolicyLevel.MASK)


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


async def evaluate_project_access(
    db: AsyncSession,
    *,
    ctx: TenantContext,
    project_id: UUID,
) -> ProjectAccessResult:
    """判定当前运行者对指定分析项目的角色与操作边界（排障会话一律拒绝）。"""
    empty = ProjectAccessResult(
        exists=False,
        archived=False,
        role=None,
        can_read=False,
        can_create_assets=False,
        can_edit_assets=False,
        can_run=False,
        can_manage_members=False,
    )
    if ctx.is_support_session:
        return empty

    project = await db.get(AnalysisProject, project_id)
    if project is None:
        return empty
    archived = project.status == AnalysisProjectStatus.ARCHIVED.value

    best_role: AnalysisProjectRole | None = None
    if project.owner_employee_id == ctx.employee_id:
        best_role = AnalysisProjectRole.OWNER

    direct_depts, ancestor_depts = await _load_employee_department_sets(db, employee_id=ctx.employee_id)
    members = (
        await db.scalars(select(AnalysisProjectMember).where(AnalysisProjectMember.project_id == project_id))
    ).all()
    for member in members:
        if not _subject_matches(
            member.grantee_type,
            member.grantee_id,
            member.include_descendants,
            employee_id=ctx.employee_id,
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


async def list_accessible_project_ids(db: AsyncSession, *, ctx: TenantContext) -> set[UUID]:
    """查询当前运行者有可读成员身份的全部项目编号集合。"""
    if ctx.is_support_session:
        return set()
    direct_depts, ancestor_depts = await _load_employee_department_sets(db, employee_id=ctx.employee_id)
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

    # 2. 合并合法的 allow 策略
    effective_allows: list[AnalysisDatasetPolicy] = []
    allowed_ops: set[str] = set()
    for allow in matched_allows:
        ops = {op for op in (allow.allowed_operations or []) if op in ANALYSIS_OPERATIONS} - denied_ops
        if required_operation not in ops:
            continue
        mode = DatasetRowScopeMode(allow.row_scope_mode)
        if mode is DatasetRowScopeMode.NONE:
            continue
        if mode is DatasetRowScopeMode.BUSINESS_KEY and parse_business_key_group(allow.row_scope_config or {}) is None:
            continue
        effective_allows.append(allow)
        allowed_ops.update(ops)

    if not effective_allows:
        return _deny("no_matching_policy")

    # 3. 合成行级范围（范围未知一律拒绝）
    has_all_rows = any(DatasetRowScopeMode(p.row_scope_mode) is DatasetRowScopeMode.ALL_ROWS for p in effective_allows)
    allowed_groups: list[RowScopeFilterGroup] = []
    dept_columns: set[str] = set()
    explicit_dept_ids: set[str] | None = None
    has_dept_domain = False

    if has_all_rows:
        final_mode = DatasetRowScopeMode.ALL_ROWS
    else:
        for allow in effective_allows:
            mode = DatasetRowScopeMode(allow.row_scope_mode)
            if mode is DatasetRowScopeMode.BUSINESS_KEY:
                grp = parse_business_key_group(allow.row_scope_config or {})
                if grp is not None:
                    allowed_groups.append(grp)
            elif mode is DatasetRowScopeMode.DEPARTMENT_DOMAIN:
                has_dept_domain = True
                cfg = allow.row_scope_config or {}
                col = cfg.get("column")
                if isinstance(col, str) and col.strip():
                    dept_columns.add(col.strip())
                raw_ids = cfg.get("department_ids")
                if isinstance(raw_ids, list) and raw_ids:
                    dept_set = {str(v) for v in raw_ids if v is not None and str(v) != ""}
                    explicit_dept_ids = dept_set if explicit_dept_ids is None else (explicit_dept_ids | dept_set)

        if allowed_groups and not has_dept_domain:
            final_mode = DatasetRowScopeMode.BUSINESS_KEY
        elif has_dept_domain and not allowed_groups:
            if len(dept_columns) > 1:
                return _deny("ambiguous_department_column")
            final_mode = DatasetRowScopeMode.DEPARTMENT_DOMAIN
        elif allowed_groups and has_dept_domain:
            # 同一主体同时具备业务键与部门域策略时拒绝静默降宽，要求显式统一口径。
            return _deny("mixed_row_scope_modes")
        else:
            return _deny("unknown_row_scope")

    # 4. 合成字段级策略（多条 allow 取最宽，默认 plain；再经所有命中 deny 压降，不可恢复）
    all_mentioned_cols = set(columns)
    for policy in (*effective_allows, *matched_denies):
        all_mentioned_cols.update((policy.field_policies or {}).keys())

    merged_fields: dict[str, FieldPolicyLevel] = {}
    for col in sorted(all_mentioned_cols):
        allow_levels: list[FieldPolicyLevel] = []
        for allow in effective_allows:
            raw_map = allow.field_policies or {}
            if col in raw_map:
                parsed_lvl = _parse_field_level(raw_map[col])
                allow_levels.append(parsed_lvl if parsed_lvl is not None else FieldPolicyLevel.HIDE)
            else:
                allow_levels.append(FieldPolicyLevel.PLAIN)
        level = widest_field_level(allow_levels)
        if col in field_deny_caps:
            level = cap_field_level(level, field_deny_caps[col])
        merged_fields[col] = level

    # 5. 合成模型访问档位
    best_model = DatasetModelAccessLevel.NONE
    for allow in effective_allows:
        lvl = _parse_model_level(allow.model_access_level)
        if MODEL_ACCESS_RANK[lvl] > MODEL_ACCESS_RANK[best_model]:
            best_model = lvl
    if model_deny_cap is not None and MODEL_ACCESS_RANK[model_deny_cap] < MODEL_ACCESS_RANK[best_model]:
        best_model = model_deny_cap

    return EffectiveDatasetAccess(
        allowed=True,
        denied_reason=None,
        uses_legacy_object_grants=False,
        row_scope_mode=final_mode,
        allowed_row_groups=tuple(allowed_groups),
        denied_row_groups=tuple(denied_row_groups),
        department_column=next(iter(dept_columns), None),
        allowed_department_ids=frozenset(explicit_dept_ids) if explicit_dept_ids is not None else None,
        denied_department_ids=frozenset(denied_dept_ids),
        field_levels=merged_fields,
        allowed_operations=frozenset(allowed_ops),
        model_access_level=best_model,
    )


async def evaluate_dataset_access(
    db: AsyncSession,
    *,
    ctx: TenantContext,
    dataset: AnalysisDataset,
    target_project_id: UUID | None = None,
    required_operation: str = "read",
    all_columns: Iterable[str] = (),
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
        await db.scalars(select(AnalysisDatasetPolicy).where(AnalysisDatasetPolicy.dataset_id == dataset.id))
    ).all()
    direct_depts, ancestor_depts = await _load_employee_department_sets(db, employee_id=ctx.employee_id)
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


def apply_dataset_row_and_field_policy(
    frame: pl.DataFrame,
    access: EffectiveDatasetAccess,
    *,
    allowed_department_ids: frozenset[str] | None = None,
    department_id_column: str | None = None,
    preserve_internal_columns: Iterable[str] = (),
) -> pl.DataFrame:
    """使用纯 Polars 表达式对业务表执行行级范围裁剪与字段级 hide/mask 策略。"""
    if not access.allowed:
        raise ValueError(f"数据集访问被拒绝：{access.denied_reason or 'denied'}")

    available = set(frame.columns)
    lazy = frame.lazy()

    # 1. 行级允许范围
    if access.row_scope_mode is DatasetRowScopeMode.BUSINESS_KEY:
        if not access.allowed_row_groups:
            raise ValueError("业务限行模式缺少允许条件")
        allow_expr: pl.Expr | None = None
        for grp in access.allowed_row_groups:
            g_expr = _group_expr(grp, available)
            allow_expr = g_expr if allow_expr is None else (allow_expr | g_expr)
        if allow_expr is None:
            raise ValueError("业务限行条件不能为空")
        lazy = lazy.filter(allow_expr)
    elif access.row_scope_mode is DatasetRowScopeMode.DEPARTMENT_DOMAIN:
        col = access.department_column or department_id_column
        if not col or col not in available:
            raise ValueError("部门域限行缺少有效部门映射列")
        effective_depts = allowed_department_ids if allowed_department_ids is not None else frozenset()
        if access.allowed_department_ids is not None:
            effective_depts = effective_depts & access.allowed_department_ids
        if access.denied_department_ids:
            effective_depts = effective_depts - access.denied_department_ids
        lazy = lazy.filter(pl.col(col).cast(pl.String).is_in(list(effective_depts)))
    elif access.row_scope_mode is DatasetRowScopeMode.NONE:
        raise ValueError("未知行级范围，拒绝读取")

    # 2. 行级拒绝排除（拒绝优先：支持业务键拒绝与部门域拒绝）
    if access.denied_department_ids and access.row_scope_mode is not DatasetRowScopeMode.DEPARTMENT_DOMAIN:
        col = access.department_column or department_id_column
        if not col or col not in available:
            raise ValueError("部门域拒绝策略缺少有效部门映射列")
        lazy = lazy.filter(~pl.col(col).cast(pl.String).is_in(list(access.denied_department_ids)).fill_null(False))
    for deny_grp in access.denied_row_groups:
        d_expr = _group_expr(deny_grp, available)
        lazy = lazy.filter(~d_expr.fill_null(False))

    # 3. 字段级脱敏与隐藏（物理 drop 隐藏列，防止改名/公式/SQL/导出绕过）
    protected_internals = set(preserve_internal_columns)
    mask_exprs = [
        _mask_column_expr(col, frame.schema[col])
        for col, lvl in access.field_levels.items()
        if lvl is FieldPolicyLevel.MASK and col in available and col not in protected_internals
    ]
    if mask_exprs:
        lazy = lazy.with_columns(mask_exprs)

    hide_cols = [
        col
        for col, lvl in access.field_levels.items()
        if lvl is FieldPolicyLevel.HIDE and col in available and col not in protected_internals
    ]
    if hide_cols:
        lazy = lazy.drop(hide_cols)

    return lazy.collect()


__all__ = [
    "ANALYSIS_OPERATIONS",
    "MODEL_ACCESS_RANK",
    "PROJECT_ROLE_RANK",
    "BusinessKeyFilter",
    "EffectiveDatasetAccess",
    "ProjectAccessResult",
    "RowScopeFilterGroup",
    "apply_dataset_row_and_field_policy",
    "evaluate_dataset_access",
    "evaluate_policies_in_memory",
    "evaluate_project_access",
    "list_accessible_project_ids",
    "parse_business_key_group",
]
