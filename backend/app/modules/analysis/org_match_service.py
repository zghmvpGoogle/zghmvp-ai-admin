"""Q56 按需经办员工与部门匹配授权查找表加载服务（P1-06 / #313）。

不注册为 AI 工具：本模块仅在画布校验与执行链路中按当前运行者实时权限加载授权组织查找表，
严禁向 AI 暴露原始员工工号/姓名或未授权部门统计。
"""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

import polars as pl
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import TenantContext
from app.auth.authorization import scope_filter_all
from app.auth.permissions import ORG_DEPARTMENT_READ, USER_EMPLOYEE_READ
from app.core.errors import AppError, ErrorCode
from app.db.tenant.departments import Department
from app.db.tenant.employees import Employee, EmployeeType
from app.engine.analytics.graph import Issue, PlanGraph
from app.engine.analytics.nodes import OrgMatchConfig, OrgMatchNode
from app.engine.analytics.org_match import empty_org_lookup
from app.modules.tenants import service as tenants_service


@dataclass(frozen=True, slots=True)
class _EmployeeRecord:
    employee_no: str
    display_name: str
    account_id: UUID | None
    primary_department_id: UUID | None


@dataclass(frozen=True, slots=True)
class _DepartmentRecord:
    dept_id: str
    dept_name: str
    dept_code: str | None
    parent_dept_name: str | None


def _has_org_permission(ctx: TenantContext, permission: str) -> bool:
    return not ctx.is_support_session and not ctx.is_service_account and ctx.grants.has_permission_anywhere(permission)


def _denied_error(issue: Issue, message: str) -> AppError:
    return AppError(ErrorCode.PERMISSION_DENIED, message, detail={"issues": [issue.model_dump(mode="json")]})


async def _load_authorized_employees(
    ctx: TenantContext,
    db: AsyncSession,
    *,
    max_rows: int,
) -> list[_EmployeeRecord]:
    stmt = (
        sa.select(
            Employee.employee_no,
            Employee.display_name,
            Employee.account_id,
            Employee.primary_department_id,
        )
        .where(
            Employee.employee_type == EmployeeType.MEMBER.value,
            Employee.employee_no.is_not(None),
            scope_filter_all(
                ctx,
                (USER_EMPLOYEE_READ,),
                domain_column=Employee.primary_department_id,
                owner_column=Employee.id,
            ),
        )
        .order_by(Employee.employee_no.asc(), Employee.id.asc())
        .limit(max_rows + 1)
    )
    rows = (await db.execute(stmt)).all()
    if len(rows) > max_rows:
        raise AppError(ErrorCode.ANALYSIS_LIMIT, "授权员工查找表超过行数上限")
    return [
        _EmployeeRecord(
            employee_no=str(row.employee_no),
            display_name=str(row.display_name),
            account_id=row.account_id,
            primary_department_id=row.primary_department_id,
        )
        for row in rows
        if row.employee_no is not None
    ]


async def _load_authorized_department_names(
    ctx: TenantContext,
    db: AsyncSession,
    dept_ids: set[UUID],
) -> dict[UUID, str]:
    if not dept_ids:
        return {}
    stmt = sa.select(Department.id, Department.name).where(
        Department.id.in_(dept_ids),
        scope_filter_all(ctx, (ORG_DEPARTMENT_READ,), domain_column=Department.id, owner_column=sa.null()),
    )
    return {row.id: str(row.name) for row in (await db.execute(stmt)).all()}


async def _load_authorized_departments(
    ctx: TenantContext,
    db: AsyncSession,
    *,
    max_rows: int,
) -> list[_DepartmentRecord]:
    # 仅在当前运行者已授权部门范围内关联父部门名称，绝不泄露未授权上级部门。
    visible = (
        sa.select(
            Department.id,
            Department.name,
            Department.parent_id,
            Department.dingtalk_dept_id,
        )
        .where(scope_filter_all(ctx, (ORG_DEPARTMENT_READ,), domain_column=Department.id, owner_column=sa.null()))
        .cte("org_match_visible_depts")
    )
    parent = visible.alias("org_match_parent_dept")
    stmt = (
        sa.select(
            sa.cast(visible.c.id, sa.String).label("dept_id"),
            visible.c.name.label("dept_name"),
            visible.c.dingtalk_dept_id.label("dept_code"),
            parent.c.name.label("parent_dept_name"),
        )
        .outerjoin(parent, visible.c.parent_id == parent.c.id)
        .order_by(visible.c.id.asc())
        .limit(max_rows + 1)
    )
    rows = (await db.execute(stmt)).all()
    if len(rows) > max_rows:
        raise AppError(ErrorCode.ANALYSIS_LIMIT, "授权部门查找表超过行数上限")
    return [
        _DepartmentRecord(
            dept_id=str(row.dept_id),
            dept_name=str(row.dept_name),
            dept_code=str(row.dept_code) if row.dept_code is not None else None,
            parent_dept_name=str(row.parent_dept_name) if row.parent_dept_name is not None else None,
        )
        for row in rows
    ]


def _build_employee_lookup_frame(
    config: OrgMatchConfig,
    employees: list[_EmployeeRecord],
    *,
    statuses: dict[UUID, str] | None,
    dept_names: dict[UUID, str] | None,
) -> pl.DataFrame:
    if not employees:
        return empty_org_lookup(config)
    data: dict[str, list[str | None]] = {
        "_match_key": [e.employee_no for e in employees],
        "employee_no": [e.employee_no for e in employees],
        "employee_name": [e.display_name for e in employees],
    }
    schema: dict[str, pl.DataType] = {
        "_match_key": pl.String(),
        "employee_no": pl.String(),
        "employee_name": pl.String(),
    }
    if config.include_status:
        status_map = statuses or {}
        data["employee_status"] = [
            status_map.get(e.account_id) if e.account_id is not None else None for e in employees
        ]
        schema["employee_status"] = pl.String()
    if config.include_primary_department:
        dept_map = dept_names or {}
        data["current_primary_department"] = [
            dept_map.get(e.primary_department_id) if e.primary_department_id is not None else None for e in employees
        ]
        schema["current_primary_department"] = pl.String()
    return pl.DataFrame(data, schema=schema)


def _build_department_lookup_frame(
    config: OrgMatchConfig,
    departments: list[_DepartmentRecord],
) -> pl.DataFrame:
    if not departments:
        return empty_org_lookup(config)
    if config.department_match_by == "code":
        selected = [d for d in departments if d.dept_code]
        keys: list[str | None] = [d.dept_code for d in selected]
    elif config.department_match_by == "name":
        selected = departments
        keys = [d.dept_name for d in selected]
    else:
        selected = departments
        keys = [d.dept_id for d in selected]
    if not selected:
        return empty_org_lookup(config)
    return pl.DataFrame(
        {
            "_match_key": keys,
            "department_id": [d.dept_id for d in selected],
            "department_name": [d.dept_name for d in selected],
            "parent_department_name": [d.parent_dept_name for d in selected],
        },
        schema={
            "_match_key": pl.String,
            "department_id": pl.String,
            "department_name": pl.String,
            "parent_department_name": pl.String,
        },
    )


async def load_org_match_lookups(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession | None,
    graph: PlanGraph,
    *,
    max_rows: int,
    structure_only: bool,
    raise_on_denied: bool = True,
) -> tuple[dict[str, pl.DataFrame], list[Issue]]:
    """按运行者实时权限为画布中的 org_match 节点加载授权查找表。无 org_match 节点时零查询直接返回。"""
    org_nodes = [node for node in graph.order if isinstance(node, OrgMatchNode)]
    if not org_nodes:
        return {}, []

    has_emp = _has_org_permission(ctx, USER_EMPLOYEE_READ)
    has_dept = _has_org_permission(ctx, ORG_DEPARTMENT_READ)
    lookups: dict[str, pl.DataFrame] = {}
    issues: list[Issue] = []

    cached_employees: list[_EmployeeRecord] | None = None
    cached_statuses: dict[UUID, str] | None = None
    cached_emp_dept_names: dict[UUID, str] | None = None
    cached_departments: list[_DepartmentRecord] | None = None

    for node in org_nodes:
        cfg = node.config
        if cfg.mode == "employee_no":
            if not has_emp:
                issue = Issue(code="org_match_employee_denied", node_id=node.id, field="mode")
                if raise_on_denied:
                    raise _denied_error(issue, "经办工号匹配需要员工读取权限（user:employee:read）")
                issues.append(issue)
                lookups[node.id] = empty_org_lookup(cfg)
                continue
            if cfg.include_primary_department and not has_dept:
                issue = Issue(
                    code="org_match_department_denied",
                    node_id=node.id,
                    field="include_primary_department",
                )
                if raise_on_denied:
                    raise _denied_error(issue, "附带经办人当前主部门需要部门读取权限（org:department:read）")
                issues.append(issue)
                lookups[node.id] = empty_org_lookup(cfg)
                continue
            if structure_only:
                lookups[node.id] = empty_org_lookup(cfg)
                continue
            if cached_employees is None:
                cached_employees = await _load_authorized_employees(ctx, db, max_rows=max_rows)
            if cfg.include_status and cached_statuses is None:
                if platform is None:
                    raise RuntimeError("加载经办人在职状态需要平台库会话")
                account_ids = {e.account_id for e in cached_employees if e.account_id is not None}
                account_views = await tenants_service.load_member_accounts(
                    platform, tenant_id=ctx.tenant_id, account_ids=account_ids
                )
                cached_statuses = {acc_id: view.membership_status.value for acc_id, view in account_views.items()}
            if cfg.include_primary_department and cached_emp_dept_names is None:
                dept_ids = {e.primary_department_id for e in cached_employees if e.primary_department_id is not None}
                cached_emp_dept_names = await _load_authorized_department_names(ctx, db, dept_ids)
            lookups[node.id] = _build_employee_lookup_frame(
                cfg,
                cached_employees,
                statuses=cached_statuses if cfg.include_status else None,
                dept_names=cached_emp_dept_names if cfg.include_primary_department else None,
            )
        else:
            if not has_dept:
                issue = Issue(code="org_match_department_denied", node_id=node.id, field="mode")
                if raise_on_denied:
                    raise _denied_error(issue, "部门匹配需要部门读取权限（org:department:read）")
                issues.append(issue)
                lookups[node.id] = empty_org_lookup(cfg)
                continue
            if structure_only:
                lookups[node.id] = empty_org_lookup(cfg)
                continue
            if cached_departments is None:
                cached_departments = await _load_authorized_departments(ctx, db, max_rows=max_rows)
            lookups[node.id] = _build_department_lookup_frame(cfg, cached_departments)

    return lookups, issues
