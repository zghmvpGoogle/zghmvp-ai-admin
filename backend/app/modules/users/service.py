# 列表与详情随 S6 注册为只读 AI 工具（list_filter / record_summary）；写入函数不注册 AI 工具（签定为禁止）。
"""租户受限员工服务层：逐域数据范围过滤、单条 CTE 分页计数查询、跨库一致性快照补齐、逐行手机号策略与敏感查看审计。

列表与详情查询函数（build_employee_filter_clause / fetch_employee_page / project_employee_row）保持公开，
供 S3A-M5（#56）正式导出数据源直接复用；列表与详情随 S6 注册为只读 AI 工具（`list_filter` / `record_summary`），
写入函数不注册 AI 工具（签定为禁止）。
"""

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Final, Literal
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy import func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

import app.modules.org.service as org_service
import app.modules.tenants.service as tenants_service
from app.auth import (
    TENANT_ADMIN_GUARD_LOCK_TIMEOUT,
    TenantAuditAction,
    TenantContext,
    allowed_domains,
    apply_field_policy,
    authorize_record,
    field_level,
    scope_filter,
    scope_filter_all,
    write_tenant_audit,
)
from app.auth.field_policy import FIELD_EMPLOYEE_PHONE, FieldPolicyLevel
from app.auth.guard import UtcClock, read_clock, utc_now
from app.auth.permissions import (
    USER_EMPLOYEE_EDIT,
    USER_EMPLOYEE_READ,
    USER_EMPLOYEE_UPDATE_STATUS,
)
from app.auth.tenant_audit import TenantAuditActorType, TenantAuditOutcome
from app.core.config_registry import PAGE_SIZE_MAX_KEY, get_config_value
from app.core.errors import AppError, ErrorCode
from app.db.tenant.employees import Employee, EmployeeDepartment, EmployeeType
from app.db.tenant.rbac import EmployeeRoleAssignment, Role
from app.modules.tenants.schemas import MemberAccountView
from app.modules.users.schemas import (
    EmployeeAllowedAction,
    EmployeeDepartmentSummary,
    EmployeeDetail,
    EmployeeFilterOptionsResponse,
    EmployeeListItem,
    EmployeeListResponse,
    EmployeeRoleAssignmentItem,
    EmployeeRoleSummary,
    EmployeeSortField,
    ListEmployeesQuery,
)
from app.tenancy import open_tenant_session

_EMPLOYEE_NOT_FOUND_MESSAGE: Final[str] = "员工不存在"
_EMPLOYEE_SENSITIVE_FIELDS: Final[Mapping[str, str]] = {"phone": FIELD_EMPLOYEE_PHONE}
_ROW_ACTION_PERMISSIONS: Final[tuple[tuple[EmployeeAllowedAction, str], ...]] = (
    (EmployeeAllowedAction.EDIT, USER_EMPLOYEE_EDIT),
    (EmployeeAllowedAction.TRANSFER, USER_EMPLOYEE_EDIT),
    (EmployeeAllowedAction.UPDATE_STATUS, USER_EMPLOYEE_UPDATE_STATUS),
)


@dataclass(frozen=True, slots=True)
class EmployeePlatformFilterHits:
    """平台库一致性快照预筛命中的账号集合（供租户库筛选表达式组装复用）。"""

    status_account_ids: frozenset[UUID] | None = None
    keyword_account_ids: frozenset[UUID] | None = None


@dataclass(frozen=True, slots=True)
class EmployeeRowData:
    """员工安全列显式读取载体（禁止整表 ORM 字典解包投影）。"""

    id: UUID
    account_id: UUID
    employee_no: str
    primary_department_id: UUID
    display_name: str
    position: str | None
    phone: str | None
    version: int


@dataclass(frozen=True, slots=True)
class EmployeeRowEnrichment:
    """单行员工跨库账号状态、部门名称与角色分配批量补齐载体。"""

    account: MemberAccountView
    primary_department_name: str
    part_time_departments: tuple[EmployeeDepartmentSummary, ...]
    roles: tuple[EmployeeRoleSummary, ...]
    role_assignments: tuple[EmployeeRoleAssignmentItem, ...] = ()


def _get_page_size_max() -> int:
    value = get_config_value(PAGE_SIZE_MAX_KEY)
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise TypeError(f"配置项 {PAGE_SIZE_MAX_KEY} 必须为正整数")
    return value


def _escape_like_pattern(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _extract_validated_row_fields(row: EmployeeRowData | Employee) -> EmployeeRowData:
    if isinstance(row, EmployeeRowData):
        return row
    if row.account_id is None or row.employee_no is None or row.primary_department_id is None:
        raise RuntimeError(f"正式成员员工记录 {row.id} 违反非空契约（缺少账号、工号或主部门）")
    return EmployeeRowData(
        id=row.id,
        account_id=row.account_id,
        employee_no=row.employee_no,
        primary_department_id=row.primary_department_id,
        display_name=row.display_name,
        position=row.position,
        phone=row.phone,
        version=row.version,
    )


# 供 S3A-M5 导出与列表共用的内部筛选表达式构造函数（本身不直接注册为 AI 工具；列表随 S6 注册 list_filter）。
def build_employee_filter_clause(
    ctx: TenantContext,
    query: ListEmployeesQuery,
    *,
    platform_hits: EmployeePlatformFilterHits,
    department_ids: Collection[UUID] | None = None,
    permission_codes: Sequence[str] = (USER_EMPLOYEE_READ,),
) -> ColumnElement[bool]:
    """构造员工查询统一布尔过滤条件：强制叠加数据范围，部门筛选求交集，关键字绝不匹配手机号。"""
    if not permission_codes:
        raise ValueError("permission_codes 不能为空")

    scope_expr = (
        scope_filter(
            ctx,
            permission_codes[0],
            domain_column=Employee.primary_department_id,
            owner_column=Employee.id,
        )
        if len(permission_codes) == 1
        else scope_filter_all(
            ctx,
            permission_codes,
            domain_column=Employee.primary_department_id,
            owner_column=Employee.id,
        )
    )
    clauses: list[ColumnElement[bool]] = [
        Employee.employee_type == EmployeeType.MEMBER.value,
        scope_expr,
    ]

    if query.department_id is not None:
        if department_ids is None:
            if query.include_descendants:
                raise ValueError("启用下级部门筛选时必须先通过 org.service.subtree_department_ids 展开部门集合")
            resolved_depts = frozenset({query.department_id})
        else:
            resolved_depts = frozenset(department_ids)

        if not resolved_depts:
            clauses.append(sa.false())
        else:
            clauses.append(Employee.primary_department_id.in_(resolved_depts))

    if query.member_status is not None:
        if platform_hits.status_account_ids is None:
            raise ValueError("指定 member_status 筛选时必须提供 platform_hits.status_account_ids")
        if not platform_hits.status_account_ids:
            clauses.append(sa.false())
        else:
            clauses.append(Employee.account_id.in_(platform_hits.status_account_ids))

    if query.keyword is not None:
        clean_keyword = query.keyword.strip()
        if clean_keyword:
            pattern = f"%{_escape_like_pattern(clean_keyword)}%"
            keyword_branches: list[ColumnElement[bool]] = [
                Employee.employee_no.ilike(pattern, escape="\\"),
                Employee.display_name.ilike(pattern, escape="\\"),
            ]
            if platform_hits.keyword_account_ids:
                keyword_branches.append(Employee.account_id.in_(platform_hits.keyword_account_ids))
            clauses.append(or_(*keyword_branches))

    if query.role_id is not None:
        clauses.append(
            sa.exists(
                select(sa.literal(1)).where(
                    EmployeeRoleAssignment.employee_id == Employee.id,
                    EmployeeRoleAssignment.role_id == query.role_id,
                )
            )
        )

    return sa.and_(*clauses)


# 供列表、详情与 S3A-M5 导出共用的逐行显式白名单投影函数（本身不直接注册为 AI 工具）。
def project_employee_row(
    ctx: TenantContext,
    row: EmployeeRowData | Employee,
    enrichment: EmployeeRowEnrichment,
) -> EmployeeListItem:
    """按记录所属主部门域逐行应用敏感字段策略与可执行动作判定，显式白名单逐字段构造列表行。"""
    clean_row = _extract_validated_row_fields(row)
    domain_id = clean_row.primary_department_id
    owner_id = clean_row.id

    level = field_level(
        ctx,
        FIELD_EMPLOYEE_PHONE,
        domain_id=domain_id,
        owner_employee_id=owner_id,
    )
    policy_out = apply_field_policy(
        ctx,
        {"phone": clean_row.phone},
        _EMPLOYEE_SENSITIVE_FIELDS,
        domain_id=domain_id,
        owner_employee_id=owner_id,
    )
    projected_phone = policy_out["phone"]
    if projected_phone is not None and not isinstance(projected_phone, str):
        raise TypeError(f"手机号字段策略输出类型非法：{type(projected_phone).__name__}")

    allowed_actions = [
        action
        for action, code in _ROW_ACTION_PERMISSIONS
        if authorize_record(ctx, code, domain_id=domain_id, owner_employee_id=owner_id)
    ]

    return EmployeeListItem(
        employee_id=owner_id,
        employee_no=clean_row.employee_no,
        display_name=clean_row.display_name,
        username=enrichment.account.username,
        email=enrichment.account.email,
        phone=projected_phone,
        phone_level=level,
        primary_department=EmployeeDepartmentSummary(
            department_id=domain_id,
            name=enrichment.primary_department_name,
        ),
        part_time_departments=list(enrichment.part_time_departments),
        position=clean_row.position,
        roles=list(enrichment.roles),
        member_status=enrichment.account.membership_status,
        last_login_at=enrichment.account.last_login_at,
        allowed_actions=allowed_actions,
    )


def _project_employee_detail(
    ctx: TenantContext,
    row: EmployeeRowData,
    enrichment: EmployeeRowEnrichment,
) -> EmployeeDetail:
    """在列表行逐字段白名单投影基础上显式附加角色分配明细与版本号（严禁字典解包）。"""
    item = project_employee_row(ctx, row, enrichment)
    return EmployeeDetail(
        employee_id=item.employee_id,
        employee_no=item.employee_no,
        display_name=item.display_name,
        username=item.username,
        email=item.email,
        phone=item.phone,
        phone_level=item.phone_level,
        primary_department=item.primary_department,
        part_time_departments=item.part_time_departments,
        position=item.position,
        roles=item.roles,
        member_status=item.member_status,
        last_login_at=item.last_login_at,
        allowed_actions=item.allowed_actions,
        role_assignments=list(enrichment.role_assignments),
        version=row.version,
    )


def _build_sort_expressions(
    filtered_cte: sa.CTE,
    sort: EmployeeSortField,
) -> tuple[sa.ColumnElement[object], sa.ColumnElement[object]]:
    if sort is EmployeeSortField.EMPLOYEE_NO_ASC:
        primary = filtered_cte.c.employee_no.asc()
    elif sort is EmployeeSortField.EMPLOYEE_NO_DESC:
        primary = filtered_cte.c.employee_no.desc()
    elif sort is EmployeeSortField.DISPLAY_NAME_ASC:
        primary = filtered_cte.c.display_name.asc()
    elif sort is EmployeeSortField.DISPLAY_NAME_DESC:
        primary = filtered_cte.c.display_name.desc()
    elif sort is EmployeeSortField.CREATED_AT_ASC:
        primary = filtered_cte.c.created_at.asc()
    elif sort is EmployeeSortField.CREATED_AT_DESC:
        primary = filtered_cte.c.created_at.desc()
    else:
        raise ValueError(f"不支持的员工排序字段：{sort!r}")
    return (primary, filtered_cte.c.id.asc())


async def _load_platform_filter_hits(
    platform_session: AsyncSession,
    *,
    tenant_id: UUID,
    query: ListEmployeesQuery,
) -> EmployeePlatformFilterHits:
    status_ids: frozenset[UUID] | None = None
    keyword_ids: frozenset[UUID] | None = None

    if query.member_status is not None:
        status_ids = await tenants_service.list_member_account_ids(
            platform_session,
            tenant_id=tenant_id,
            status=query.member_status,
        )
    if query.keyword is not None and query.keyword.strip():
        keyword_ids = await tenants_service.list_member_account_ids(
            platform_session,
            tenant_id=tenant_id,
            status=query.member_status,
            keyword=query.keyword,
        )
    return EmployeePlatformFilterHits(
        status_account_ids=status_ids,
        keyword_account_ids=keyword_ids,
    )


async def _enrich_employee_rows(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    rows: Sequence[EmployeeRowData],
    *,
    include_assignments: bool,
) -> dict[UUID, EmployeeRowEnrichment]:
    if not rows:
        return {}

    employee_ids = [item.id for item in rows]
    account_ids = [item.account_id for item in rows]
    primary_dept_ids = {item.primary_department_id for item in rows}

    pt_pairs = (
        await tenant_session.execute(
            select(EmployeeDepartment.employee_id, EmployeeDepartment.department_id).where(
                EmployeeDepartment.employee_id.in_(employee_ids)
            )
        )
    ).all()

    assign_rows = (
        await tenant_session.execute(
            select(
                EmployeeRoleAssignment.id,
                EmployeeRoleAssignment.employee_id,
                EmployeeRoleAssignment.role_id,
                Role.name,
                EmployeeRoleAssignment.department_id,
            )
            .join(Role, Role.id == EmployeeRoleAssignment.role_id)
            .where(EmployeeRoleAssignment.employee_id.in_(employee_ids))
        )
    ).all()

    all_dept_ids: set[UUID] = set(primary_dept_ids) | {pair[1] for pair in pt_pairs}
    if include_assignments:
        all_dept_ids.update(row[4] for row in assign_rows)

    dept_names = await org_service.get_department_names(tenant_session, all_dept_ids)
    member_accounts = await tenants_service.load_member_accounts(
        platform_session,
        tenant_id=ctx.tenant_id,
        account_ids=account_ids,
    )

    pt_by_emp: dict[UUID, list[EmployeeDepartmentSummary]] = {eid: [] for eid in employee_ids}
    for emp_id, dept_id in pt_pairs:
        dept_name = dept_names.get(dept_id)
        if dept_name is None:
            raise RuntimeError(f"租户 {ctx.tenant_id} 员工 {emp_id} 关联的兼职部门 {dept_id} 不存在")
        pt_by_emp[emp_id].append(EmployeeDepartmentSummary(department_id=dept_id, name=dept_name))

    roles_by_emp: dict[UUID, dict[UUID, str]] = {eid: {} for eid in employee_ids}
    assignments_by_emp: dict[UUID, list[EmployeeRoleAssignmentItem]] = {eid: [] for eid in employee_ids}
    for assign_id, emp_id, role_id, role_name, dept_id in assign_rows:
        roles_by_emp[emp_id][role_id] = role_name
        if include_assignments:
            dept_name = dept_names.get(dept_id)
            if dept_name is None:
                raise RuntimeError(f"租户 {ctx.tenant_id} 角色分配 {assign_id} 引用的部门 {dept_id} 不存在")
            assignments_by_emp[emp_id].append(
                EmployeeRoleAssignmentItem(
                    assignment_id=assign_id,
                    role=EmployeeRoleSummary(role_id=role_id, name=role_name),
                    department=EmployeeDepartmentSummary(department_id=dept_id, name=dept_name),
                )
            )

    enrichments: dict[UUID, EmployeeRowEnrichment] = {}
    for item in rows:
        account_view = member_accounts.get(item.account_id)
        if account_view is None:
            raise RuntimeError(
                f"租户 {ctx.tenant_id} 员工 {item.id}（账号 {item.account_id}）缺少对应的平台成员关系记录"
            )
        primary_name = dept_names.get(item.primary_department_id)
        if primary_name is None:
            raise RuntimeError(f"租户 {ctx.tenant_id} 员工 {item.id} 的主部门 {item.primary_department_id} 不存在")

        sorted_pt = tuple(
            sorted(
                pt_by_emp[item.id],
                key=lambda d: (d.name, d.department_id),
            )
        )
        sorted_roles = tuple(
            EmployeeRoleSummary(role_id=rid, name=rname)
            for rid, rname in sorted(roles_by_emp[item.id].items(), key=lambda kv: (kv[1], kv[0]))
        )
        sorted_assignments = (
            tuple(
                sorted(
                    assignments_by_emp[item.id],
                    key=lambda a: (a.role.name, a.department.name, a.assignment_id),
                )
            )
            if include_assignments
            else ()
        )
        enrichments[item.id] = EmployeeRowEnrichment(
            account=account_view,
            primary_department_name=primary_name,
            part_time_departments=sorted_pt,
            roles=sorted_roles,
            role_assignments=sorted_assignments,
        )
    return enrichments


async def _fetch_employee_page_in_snapshot(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    query: ListEmployeesQuery,
    *,
    permission_codes: Sequence[str] = (USER_EMPLOYEE_READ,),
) -> EmployeeListResponse:
    effective_page_size = min(query.page_size, _get_page_size_max())
    offset = (query.page - 1) * effective_page_size

    platform_hits = await _load_platform_filter_hits(
        platform_session,
        tenant_id=ctx.tenant_id,
        query=query,
    )

    department_ids: frozenset[UUID] | None = None
    if query.department_id is not None:
        department_ids = await org_service.subtree_department_ids(
            tenant_session,
            query.department_id,
            include_descendants=query.include_descendants,
        )

    filter_clause = build_employee_filter_clause(
        ctx,
        query,
        platform_hits=platform_hits,
        department_ids=department_ids,
        permission_codes=permission_codes,
    )

    # 单条租户 SQL（CTE + LEFT OUTER JOIN）同时返回真实 total 与当前页安全列，页码越界时仍精准返回 total > 0。
    filtered_cte = (
        select(
            Employee.id.label("id"),
            Employee.account_id.label("account_id"),
            Employee.employee_no.label("employee_no"),
            Employee.primary_department_id.label("primary_department_id"),
            Employee.display_name.label("display_name"),
            Employee.position.label("position"),
            Employee.phone.label("phone"),
            Employee.version.label("version"),
            Employee.created_at.label("created_at"),
        )
        .where(filter_clause)
        .cte("filtered")
    )
    counted_cte = select(func.count().label("total")).select_from(filtered_cte).cte("counted")
    sort_exprs = _build_sort_expressions(filtered_cte, query.sort)
    paged_cte = (
        select(
            filtered_cte.c.id,
            filtered_cte.c.account_id,
            filtered_cte.c.employee_no,
            filtered_cte.c.primary_department_id,
            filtered_cte.c.display_name,
            filtered_cte.c.position,
            filtered_cte.c.phone,
            filtered_cte.c.version,
            func.row_number().over(order_by=sort_exprs).label("rn"),
        )
        .order_by(*sort_exprs)
        .offset(offset)
        .limit(effective_page_size)
        .cte("paged")
    )
    combined_stmt = (
        select(
            counted_cte.c.total,
            paged_cte.c.id,
            paged_cte.c.account_id,
            paged_cte.c.employee_no,
            paged_cte.c.primary_department_id,
            paged_cte.c.display_name,
            paged_cte.c.position,
            paged_cte.c.phone,
            paged_cte.c.version,
        )
        .select_from(counted_cte.outerjoin(paged_cte, sa.true()))
        .order_by(paged_cte.c.rn.asc().nulls_last())
    )

    result_rows = (await tenant_session.execute(combined_stmt)).all()
    if not result_rows:
        return EmployeeListResponse(items=[], total=0, page=query.page, page_size=effective_page_size)

    total = int(result_rows[0][0])
    page_rows: list[EmployeeRowData] = []
    for raw in result_rows:
        emp_id = raw[1]
        if emp_id is None:
            continue
        account_id = raw[2]
        employee_no = raw[3]
        primary_dept_id = raw[4]
        if account_id is None or employee_no is None or primary_dept_id is None:
            raise RuntimeError(f"正式成员员工记录 {emp_id} 违反非空契约（缺少账号、工号或主部门）")
        page_rows.append(
            EmployeeRowData(
                id=emp_id,
                account_id=account_id,
                employee_no=employee_no,
                primary_department_id=primary_dept_id,
                display_name=raw[5],
                position=raw[6],
                phone=raw[7],
                version=int(raw[8]),
            )
        )

    if not page_rows:
        return EmployeeListResponse(items=[], total=total, page=query.page, page_size=effective_page_size)

    enrichments = await _enrich_employee_rows(
        ctx,
        tenant_session,
        platform_session,
        page_rows,
        include_assignments=False,
    )
    items = [project_employee_row(ctx, row, enrichments[row.id]) for row in page_rows]
    return EmployeeListResponse(
        items=items,
        total=total,
        page=query.page,
        page_size=effective_page_size,
    )


# 供 S3A-M5（#56）导出数据源与本模块列表接口共用的分页查询函数；列表随 S6 注册为只读 AI 工具（list_filter）。
async def fetch_employee_page(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    query: ListEmployeesQuery,
    *,
    permission_codes: Sequence[str] = (USER_EMPLOYEE_READ,),
) -> EmployeeListResponse:
    """在单一平台库 REPEATABLE READ 只读快照与租户库只读快照上执行单页员工查询与逐行脱敏投影。"""
    if not platform_session.in_transaction():
        async with platform_session.begin():
            await platform_session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            return await _fetch_employee_page_in_snapshot(
                ctx,
                tenant_session,
                platform_session,
                query,
                permission_codes=permission_codes,
            )
    return await _fetch_employee_page_in_snapshot(
        ctx,
        tenant_session,
        platform_session,
        query,
        permission_codes=permission_codes,
    )


async def _commit_sensitive_viewed_audit(
    ctx: TenantContext,
    platform_session: AsyncSession,
    *,
    view: Literal["list", "detail"],
    plain_employee_ids: Sequence[UUID],
    target_id: UUID | None,
    clock: UtcClock,
) -> None:
    """在短生命周期 READ COMMITTED 读写租户会话中写入并提交敏感手机号明文查看审计（规避 PG 18 40001）。"""
    if not plain_employee_ids:
        return
    now = read_clock(clock)
    async with (
        open_tenant_session(
            ctx.tenant_id,
            platform_session=platform_session,
            now=now,
        ) as audit_session,
        audit_session.begin(),
    ):
        await audit_session.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED, READ WRITE"))
        await audit_session.execute(text(f"SET LOCAL lock_timeout = '{TENANT_ADMIN_GUARD_LOCK_TIMEOUT}'"))
        await write_tenant_audit(
            audit_session,
            action=TenantAuditAction.EMPLOYEE_SENSITIVE_VIEWED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=ctx.account_id,
            actor_employee_id=ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="employee",
            target_id=target_id,
            detail={
                "view": view,
                "plain_row_count": len(plain_employee_ids),
                "employee_ids": ",".join(str(eid) for eid in plain_employee_ids),
            },
        )


# 随 S6 注册为只读 AI 工具（list_filter）。
async def list_employees(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    query: ListEmployeesQuery,
    *,
    clock: UtcClock = utc_now,
) -> EmployeeListResponse:
    """分页查询受限员工列表；若结果中含明文手机号，先释放只读租户事务再于短 RC 会话提交访问审计后返回。"""
    async with platform_session.begin():
        await platform_session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        response = await _fetch_employee_page_in_snapshot(
            ctx,
            tenant_session,
            platform_session,
            query,
        )
        plain_ids = [
            item.employee_id
            for item in response.items
            if item.phone_level is FieldPolicyLevel.PLAIN and item.phone is not None
        ]
        if plain_ids:
            # 提前结束只读租户事务以归还连接池连接，随后在短 READ COMMITTED 会话中提交访问审计。
            await tenant_session.rollback()
            await _commit_sensitive_viewed_audit(
                ctx,
                platform_session,
                view="list",
                plain_employee_ids=plain_ids,
                target_id=None,
                clock=clock,
            )
        return response


# 随 S6 注册为只读 AI 工具（record_summary）。
async def get_employee(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    employee_id: UUID,
    *,
    clock: UtcClock = utc_now,
) -> EmployeeDetail:
    """按编号查询可见范围内的员工详情；范围外、系统用户或不存在统一返回 NOT_FOUND。"""
    async with platform_session.begin():
        await platform_session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        raw = (
            await tenant_session.execute(
                select(
                    Employee.id,
                    Employee.account_id,
                    Employee.employee_no,
                    Employee.primary_department_id,
                    Employee.display_name,
                    Employee.position,
                    Employee.phone,
                    Employee.version,
                ).where(
                    Employee.id == employee_id,
                    Employee.employee_type == EmployeeType.MEMBER.value,
                    scope_filter(
                        ctx,
                        USER_EMPLOYEE_READ,
                        domain_column=Employee.primary_department_id,
                        owner_column=Employee.id,
                    ),
                )
            )
        ).one_or_none()
        if raw is None:
            raise AppError(ErrorCode.NOT_FOUND, _EMPLOYEE_NOT_FOUND_MESSAGE)

        account_id = raw[1]
        employee_no = raw[2]
        primary_dept_id = raw[3]
        if account_id is None or employee_no is None or primary_dept_id is None:
            raise RuntimeError(f"正式成员员工记录 {raw[0]} 违反非空契约（缺少账号、工号或主部门）")

        emp_row = EmployeeRowData(
            id=raw[0],
            account_id=account_id,
            employee_no=employee_no,
            primary_department_id=primary_dept_id,
            display_name=raw[4],
            position=raw[5],
            phone=raw[6],
            version=int(raw[7]),
        )
        enrichments = await _enrich_employee_rows(
            ctx,
            tenant_session,
            platform_session,
            (emp_row,),
            include_assignments=True,
        )
        detail = _project_employee_detail(ctx, emp_row, enrichments[emp_row.id])

        if detail.phone_level is FieldPolicyLevel.PLAIN and detail.phone is not None:
            await tenant_session.rollback()
            await _commit_sensitive_viewed_audit(
                ctx,
                platform_session,
                view="detail",
                plain_employee_ids=(detail.employee_id,),
                target_id=detail.employee_id,
                clock=clock,
            )
        return detail


# 不注册为 AI 工具：前端筛选栏下拉选项元数据接口，AI 列表筛选随 S6 直接经 list_filter 工具完成。
async def list_employee_filter_options(
    ctx: TenantContext,
    tenant_session: AsyncSession,
) -> EmployeeFilterOptionsResponse:
    """查询当前主体在员工管理页可选的部门森林（含本人范围主部门与祖先补全）及本租户角色列表。"""
    readable_dept_ids: set[UUID] = {
        dom if isinstance(dom, UUID) else UUID(str(dom)) for dom in allowed_domains(ctx, USER_EMPLOYEE_READ)
    }

    own_primary_dept_id = (
        await tenant_session.execute(
            select(Employee.primary_department_id).where(
                Employee.id == ctx.employee_id,
                Employee.employee_type == EmployeeType.MEMBER.value,
            )
        )
    ).scalar_one_or_none()
    if own_primary_dept_id is not None and authorize_record(
        ctx,
        USER_EMPLOYEE_READ,
        domain_id=own_primary_dept_id,
        owner_employee_id=ctx.employee_id,
    ):
        readable_dept_ids.add(own_primary_dept_id)

    departments = await org_service.build_selectable_department_forest(tenant_session, readable_dept_ids)
    role_rows = (
        await tenant_session.execute(select(Role.id, Role.name).order_by(Role.name.asc(), Role.id.asc()))
    ).all()
    roles = [EmployeeRoleSummary(role_id=row[0], name=row[1]) for row in role_rows]
    return EmployeeFilterOptionsResponse(departments=departments, roles=roles)


__all__ = [
    "EmployeePlatformFilterHits",
    "EmployeeRowData",
    "EmployeeRowEnrichment",
    "build_employee_filter_clause",
    "fetch_employee_page",
    "get_employee",
    "list_employee_filter_options",
    "list_employees",
    "project_employee_row",
]
