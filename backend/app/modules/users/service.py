# 列表与详情随 S6 注册为只读 AI 工具（list_filter / record_summary）；
# 写入函数不注册为 AI 工具，签定表禁止 AI 执行员工写入与成员状态变更。
"""租户受限员工服务层：逐域范围查询、逐行手机号策略、新建跨库补偿、编辑、调岗及成员停启用撤销会话。

列表与详情查询函数（build_employee_filter_clause / fetch_employee_page / project_employee_row）保持公开，
供 S3A-M5（#56）正式导出数据源直接复用；列表与详情随 S6 注册为只读 AI 工具（`list_filter` / `record_summary`）。
写入函数不注册为 AI 工具，签定表禁止 AI 执行员工写入与成员状态变更。
"""

import asyncio
import contextlib
import logging
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, Literal, NoReturn
from uuid import UUID, uuid4

import sqlalchemy as sa
from fastapi.responses import Response
from psycopg import errors as psycopg_errors
from pydantic import JsonValue
from sqlalchemy import delete, func, or_, select, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession
from sqlalchemy.sql.elements import ColumnElement

import app.modules.exports.service as exports_service
import app.modules.org.service as org_service
import app.modules.platform.service as platform_service
import app.modules.session.service as session_service
import app.modules.tenants.service as tenants_service
from app.auth import (
    TENANT_ADMIN_GUARD_LOCK_TIMEOUT,
    PolicyChangePublisher,
    SensitiveViewedSource,
    TenantAuditAction,
    TenantContext,
    align_read_grants_to_snapshot,
    allowed_domains,
    apply_field_policy,
    authorize_record,
    bump_policy_version,
    ensure_tenant_admin_remains,
    field_level,
    has_permission_anywhere,
    lock_policy_version,
    lock_tenant_membership_guard,
    refresh_tenant_grants,
    scope_filter,
    scope_filter_all,
    write_tenant_audit,
)
from app.auth.field_policy import FIELD_EMPLOYEE_PHONE, FieldPolicyLevel
from app.auth.guard import UtcClock, enter_tenant_write_guard, read_clock, utc_now
from app.auth.permissions import (
    USER_EMPLOYEE_CREATE,
    USER_EMPLOYEE_EDIT,
    USER_EMPLOYEE_EXPORT,
    USER_EMPLOYEE_READ,
    USER_EMPLOYEE_UPDATE_STATUS,
)
from app.auth.sessions import revoke_grantor_support_sessions
from app.auth.tenant_audit import TenantAuditActorType, TenantAuditOutcome
from app.core.config_registry import (
    PAGE_SIZE_MAX_KEY,
    USERS_TRANSFER_REVOKE_OLD_ROLES_KEY,
)
from app.core.config_store import get_config_value, get_tenant_config_value
from app.core.errors import AppError, ErrorCode
from app.core.security import generate_temporary_password, hash_password_async
from app.core.settings import FileDeliveryMode
from app.db.platform.accounts import PlatformAccountStatus
from app.db.platform.audit import AuditAction, AuditActorType, AuditOutcome, record_platform_audit
from app.db.platform.session import create_platform_session_factory
from app.db.platform.tenants import Tenant, TenantMembershipStatus
from app.db.tenant.departments import Department
from app.db.tenant.employees import Employee, EmployeeDepartment, EmployeeType
from app.db.tenant.rbac import EmployeeRoleAssignment, Role
from app.modules.tenants.schemas import MemberAccountView
from app.modules.users.schemas import (
    CreateEmployeeExportRequest,
    CreateEmployeeRequest,
    EmployeeAllowedAction,
    EmployeeCreatedResponse,
    EmployeeDepartmentSummary,
    EmployeeDetail,
    EmployeeFilterOptionsResponse,
    EmployeeListItem,
    EmployeeListResponse,
    EmployeeRoleAssignmentItem,
    EmployeeRoleSummary,
    EmployeeSortField,
    ExistingEmployeeAccountInput,
    ExportJobResponse,
    ExportScope,
    ListEmployeesQuery,
    NewEmployeeAccountInput,
    PreviewEmployeeTransferRequest,
    PreviewEmployeeTransferResponse,
    TransferEmployeeRequest,
    UpdateEmployeeRequest,
)
from app.tenancy import open_tenant_provisioning_session, open_tenant_session

logger = logging.getLogger(__name__)

_EMPLOYEE_NOT_FOUND_MESSAGE: Final[str] = "员工不存在"
_EMPLOYEE_CONFLICT_MESSAGE: Final[str] = "员工资料已被他人修改，请刷新后重试"
_DUPLICATE_EMPLOYEE_NO_MESSAGE: Final[str] = "工号已被其他员工使用"
_ALREADY_EMPLOYEE_MESSAGE: Final[str] = "该账号已是本租户员工"
_ACCOUNT_NOT_FOUND_MESSAGE: Final[str] = "未找到该平台账号，请输入准确的用户名或邮箱"
_QUOTA_EXCEEDED_MESSAGE: Final[str] = "本租户成员数已达到套餐用户数上限，请联系平台管理员"
_MEMBERSHIP_DISABLED_REASON: Final[str] = "membership_disabled"
_EMPLOYEE_NO_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_PHONE_RE: Final[re.Pattern[str]] = re.compile(r"^1[0-9]{10}$")
_EMPLOYEE_SENSITIVE_FIELDS: Final[Mapping[str, str]] = {"phone": FIELD_EMPLOYEE_PHONE}
_PG_BIGINT_MAX: Final[int] = 9_223_372_036_854_775_807
_TRANSFER_TARGET_READ_DENIED_MESSAGE: Final[str] = "调岗后无权查看该员工，不能调入该部门"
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


def _account_id_any_expr(ids: Collection[UUID]) -> ColumnElement[bool]:
    """将账号 UUID 集合编码为单个 PostgreSQL uuid[] 数组参数匹配，规避 65,535 绑定参数上限。"""
    id_list = list(ids)
    if not id_list:
        return sa.false()
    return Employee.account_id == sa.any_(sa.cast(id_list, ARRAY(PG_UUID(as_uuid=True))))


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
            clauses.append(_account_id_any_expr(platform_hits.status_account_ids))

    if query.keyword is not None:
        clean_keyword = query.keyword.strip()
        if clean_keyword:
            pattern = f"%{_escape_like_pattern(clean_keyword)}%"
            keyword_branches: list[ColumnElement[bool]] = [
                Employee.employee_no.ilike(pattern, escape="\\"),
                Employee.display_name.ilike(pattern, escape="\\"),
            ]
            if platform_hits.keyword_account_ids:
                keyword_branches.append(_account_id_any_expr(platform_hits.keyword_account_ids))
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
                EmployeeRoleAssignment.expires_at,
                EmployeeRoleAssignment.approval_id,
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
    now_utc = utc_now()
    for assign_id, emp_id, role_id, role_name, dept_id, exp_at, approval_id in assign_rows:
        if exp_at is None or now_utc < exp_at:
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
                    expires_at=exp_at,
                    expired=exp_at is not None and now_utc >= exp_at,
                    approval_id=approval_id,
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
    paged_base = select(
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
    if offset > _PG_BIGINT_MAX:
        paged_cte = paged_base.where(sa.false()).offset(0).limit(effective_page_size).cte("paged")
    else:
        paged_cte = paged_base.order_by(*sort_exprs).offset(offset).limit(effective_page_size).cte("paged")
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
    """按 T -> P 因果序对齐租户只读快照与平台 REPEATABLE READ 只读快照，执行单页查询与逐行脱敏投影。"""
    if platform_session.in_transaction():
        p_state = (
            await platform_session.execute(
                text("SELECT current_setting('transaction_isolation'), current_setting('transaction_read_only')")
            )
        ).one()
        p_iso = str(p_state[0]).strip().lower()
        p_ro = str(p_state[1]).strip().lower()
        if p_ro != "on" or p_iso not in {"repeatable read", "serializable"}:
            raise RuntimeError("员工分页查询要求已开启事务的平台库会话必须为 REPEATABLE READ, READ ONLY")
        aligned_ctx = await align_read_grants_to_snapshot(ctx, tenant_session)
        return await _fetch_employee_page_in_snapshot(
            aligned_ctx,
            tenant_session,
            platform_session,
            query,
            permission_codes=permission_codes,
        )

    aligned_ctx = await align_read_grants_to_snapshot(ctx, tenant_session)
    async with platform_session.begin():
        await platform_session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        return await _fetch_employee_page_in_snapshot(
            aligned_ctx,
            tenant_session,
            platform_session,
            query,
            permission_codes=permission_codes,
        )


async def _write_sensitive_viewed_in_tx(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    *,
    view: SensitiveViewedSource,
    plain_employee_ids: Sequence[UUID],
    target_id: UUID | None,
) -> None:
    """在当前可写租户事务内写入敏感手机号明文查看审计（由调用方统一 commit）。"""
    if not plain_employee_ids:
        return
    await write_tenant_audit(
        tenant_session,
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


async def _commit_sensitive_viewed_audit(
    ctx: TenantContext,
    platform_session: AsyncSession,
    *,
    view: SensitiveViewedSource,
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
        await _write_sensitive_viewed_in_tx(
            ctx,
            audit_session,
            view=view,
            plain_employee_ids=plain_employee_ids,
            target_id=target_id,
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
    """分页查询受限员工列表（先冻结 T 快照对齐授权，后冻结 P 快照）；含明文手机号时提交访问审计后返回。"""
    aligned_ctx = await align_read_grants_to_snapshot(ctx, tenant_session)
    async with platform_session.begin():
        await platform_session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        response = await _fetch_employee_page_in_snapshot(
            aligned_ctx,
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
            aligned_ctx,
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
    """按编号查询可见范围内的员工详情（先冻结 T 快照对齐授权，后冻结 P 快照）；范围外或不存在统一返回 NOT_FOUND。"""
    aligned_ctx = await align_read_grants_to_snapshot(ctx, tenant_session)
    emp_row = await _load_visible_member_employee(aligned_ctx, tenant_session, employee_id)
    async with platform_session.begin():
        await platform_session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        enrichments = await _enrich_employee_rows(
            aligned_ctx,
            tenant_session,
            platform_session,
            (emp_row,),
            include_assignments=True,
        )
    detail = _project_employee_detail(aligned_ctx, emp_row, enrichments[emp_row.id])
    if detail.phone_level is FieldPolicyLevel.PLAIN and detail.phone is not None:
        await tenant_session.rollback()
        await _commit_sensitive_viewed_audit(
            aligned_ctx,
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
    aligned_ctx = await align_read_grants_to_snapshot(ctx, tenant_session)
    readable_dept_ids: set[UUID] = {
        dom if isinstance(dom, UUID) else UUID(str(dom)) for dom in allowed_domains(aligned_ctx, USER_EMPLOYEE_READ)
    }

    if not aligned_ctx.is_support_session:
        own_primary_dept_id = (
            await tenant_session.execute(
                select(Employee.primary_department_id).where(
                    Employee.id == aligned_ctx.employee_id,
                    Employee.employee_type == EmployeeType.MEMBER.value,
                )
            )
        ).scalar_one_or_none()
        if own_primary_dept_id is not None and authorize_record(
            aligned_ctx,
            USER_EMPLOYEE_READ,
            domain_id=own_primary_dept_id,
            owner_employee_id=aligned_ctx.employee_id,
        ):
            readable_dept_ids.add(own_primary_dept_id)

    departments = await org_service.build_selectable_department_forest(tenant_session, readable_dept_ids)
    role_rows = (
        await tenant_session.execute(select(Role.id, Role.name).order_by(Role.name.asc(), Role.id.asc()))
    ).all()
    roles = [EmployeeRoleSummary(role_id=row[0], name=row[1]) for row in role_rows]
    return EmployeeFilterOptionsResponse(departments=departments, roles=roles)


@dataclass(frozen=True, slots=True)
class _PreparedCreateEmployeeInput:
    """S0 预锁阶段完成的纯入参规范化与新建账号一次性密码哈希载体。"""

    account_mode: Literal["existing", "new"]
    clean_login: str | None
    clean_username: str | None
    clean_account_display_name: str | None
    clean_email: str | None
    initial_password: str | None
    password_hash: str | None
    employee_no: str
    display_name: str
    phone: str | None
    position: str | None


def _as_utc_or_none(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _field_error(loc: Sequence[str | int], code: str, message: str) -> dict[str, JsonValue]:
    return {"loc": list(loc), "code": code, "message": message}


def _validation_error(loc: Sequence[str | int], code: str, message: str) -> AppError:
    return AppError(
        ErrorCode.VALIDATION_FAILED,
        message,
        detail={"fields": [_field_error(loc, code, message)]},
    )


def _raise_validation_error(loc: Sequence[str | int], code: str, message: str) -> NoReturn:
    raise _validation_error(loc, code, message)


def _raise_validation_errors(fields: Sequence[JsonValue], fallback: str = "请求参数校验失败") -> NoReturn:
    message = fallback
    if fields and isinstance(fields[0], dict):
        first_msg = fields[0].get("message")
        if isinstance(first_msg, str) and first_msg:
            message = first_msg
    raise AppError(
        ErrorCode.VALIDATION_FAILED,
        message,
        detail={"fields": list(fields)},
    )


def _normalize_employee_no(raw_value: str) -> str:
    if "\x00" in raw_value:
        _raise_validation_error(("body", "employee_no"), "invalid_employee_no", "工号不能包含非法空字符")
    cleaned = raw_value.strip()
    if not _EMPLOYEE_NO_RE.fullmatch(cleaned):
        _raise_validation_error(
            ("body", "employee_no"),
            "invalid_employee_no",
            "工号须为 1–32 位字母、数字、下划线（_）或连字符（-）",
        )
    return cleaned


def _normalize_employee_display_name(raw_value: str) -> str:
    if "\x00" in raw_value:
        _raise_validation_error(("body", "display_name"), "invalid_display_name", "员工姓名不能包含非法空字符")
    cleaned = raw_value.strip()
    if not cleaned or len(cleaned) > 128:
        _raise_validation_error(("body", "display_name"), "invalid_display_name", "员工姓名长度须为 1–128 个字符")
    return cleaned


def _normalize_phone(raw_value: str | None) -> str | None:
    if raw_value is None:
        return None
    if "\x00" in raw_value:
        _raise_validation_error(("body", "phone"), "invalid_phone", "手机号不能包含非法空字符")
    cleaned = raw_value.strip()
    if not _PHONE_RE.fullmatch(cleaned):
        _raise_validation_error(("body", "phone"), "invalid_phone", "手机号格式无效，请输入 11 位大陆手机号")
    return cleaned


def _normalize_position(raw_value: str | None) -> str | None:
    if raw_value is None:
        return None
    if "\x00" in raw_value:
        _raise_validation_error(("body", "position"), "invalid_position", "岗位不能包含非法空字符")
    cleaned = raw_value.strip()
    if not cleaned or len(cleaned) > 64:
        _raise_validation_error(("body", "position"), "invalid_position", "岗位不能为空白且长度不能超过 64 个字符")
    return cleaned


def _remap_platform_account_error(exc: AppError) -> AppError:
    if exc.code is not ErrorCode.VALIDATION_FAILED:
        return exc
    raw_fields = exc.detail.get("fields") if isinstance(exc.detail, dict) else None
    if not isinstance(raw_fields, list) or not raw_fields:
        return _validation_error(("body", "account"), "validation_error", exc.message)
    remapped: list[JsonValue] = []
    for item in raw_fields:
        if isinstance(item, dict):
            raw_loc = item.get("loc")
            tail = (
                [part if isinstance(part, int) else str(part) for part in raw_loc] if isinstance(raw_loc, list) else []
            )
            code = str(item.get("code", "validation_error"))
            msg = str(item.get("message", exc.message))
            remapped.append(_field_error(("body", "account", *tail), code, msg))
    if not remapped:
        return _validation_error(("body", "account"), "validation_error", exc.message)
    first = remapped[0]
    first_msg = str(first.get("message", exc.message)) if isinstance(first, dict) else exc.message
    return AppError(ErrorCode.VALIDATION_FAILED, first_msg, detail={"fields": remapped})


def _map_employee_integrity_error(exc: IntegrityError) -> AppError | None:
    orig = exc.orig
    if not isinstance(orig, psycopg_errors.UniqueViolation):
        return None
    constraint_name = orig.diag.constraint_name
    if constraint_name == "uq_employees_account_id":
        return _validation_error(("body", "account", "login"), "already_employee", _ALREADY_EMPLOYEE_MESSAGE)
    if constraint_name == "uq_employees_employee_no":
        return _validation_error(("body", "employee_no"), "duplicate_employee_no", _DUPLICATE_EMPLOYEE_NO_MESSAGE)
    return None


async def _prepare_create_employee_input(payload: CreateEmployeeRequest) -> _PreparedCreateEmployeeInput:
    """S0 预锁阶段：在获取任何数据库锁之前完成入参校验，并在新建账号模式下预计算一次性密码哈希。"""
    clean_employee_no = _normalize_employee_no(payload.employee_no)
    clean_display_name = _normalize_employee_display_name(payload.display_name)
    clean_phone = _normalize_phone(payload.phone)
    clean_position = _normalize_position(payload.position)

    account_input = payload.account
    if isinstance(account_input, ExistingEmployeeAccountInput):
        if "\x00" in account_input.login:
            _raise_validation_error(("body", "account", "login"), "invalid_login", "登录标识不能包含非法空字符")
        clean_login = account_input.login.strip()
        if not clean_login or len(clean_login) > 320:
            _raise_validation_error(("body", "account", "login"), "invalid_login", "请输入有效的用户名或邮箱")
        return _PreparedCreateEmployeeInput(
            account_mode="existing",
            clean_login=clean_login,
            clean_username=None,
            clean_account_display_name=None,
            clean_email=None,
            initial_password=None,
            password_hash=None,
            employee_no=clean_employee_no,
            display_name=clean_display_name,
            phone=clean_phone,
            position=clean_position,
        )

    assert isinstance(account_input, NewEmployeeAccountInput)
    account_fields: list[JsonValue] = []
    clean_username = ""
    clean_account_display_name = ""
    clean_email = ""
    for validator, raw_val, field_name in (
        (platform_service.normalize_and_validate_username, account_input.username, "username"),
        (platform_service.normalize_and_validate_display_name, account_input.display_name, "display_name"),
        (platform_service.normalize_and_validate_email, account_input.email, "email"),
    ):
        try:
            validated = validator(raw_val)
        except AppError as exc:
            remapped = _remap_platform_account_error(exc)
            remapped_fields = remapped.detail.get("fields") if remapped.detail else None
            if isinstance(remapped_fields, list):
                account_fields.extend(remapped_fields)
            else:
                account_fields.append(_field_error(("body", "account", field_name), "validation_error", exc.message))
        else:
            if field_name == "username":
                clean_username = validated
            elif field_name == "display_name":
                clean_account_display_name = validated
            else:
                clean_email = validated

    if account_fields:
        _raise_validation_errors(account_fields, "新建平台账号参数校验失败")

    initial_password = generate_temporary_password(username=clean_username)
    password_hash = await hash_password_async(initial_password)
    return _PreparedCreateEmployeeInput(
        account_mode="new",
        clean_login=None,
        clean_username=clean_username,
        clean_account_display_name=clean_account_display_name,
        clean_email=clean_email,
        initial_password=initial_password,
        password_hash=password_hash,
        employee_no=clean_employee_no,
        display_name=clean_display_name,
        phone=clean_phone,
        position=clean_position,
    )


def _raise_plan_quota_exceeded(*, limit: int, current: int) -> NoReturn:
    raise AppError(
        ErrorCode.PLAN_LIMIT_EXCEEDED,
        _QUOTA_EXCEEDED_MESSAGE,
        detail={"quota": "max_users", "limit": limit, "current": current},
    )


async def _validate_part_time_departments(
    tenant_session: AsyncSession,
    *,
    primary_department_id: UUID,
    part_time_department_ids: Sequence[UUID],
    known_department_names: Mapping[UUID, str] | None = None,
) -> dict[UUID, str]:
    dept_names = (
        dict(known_department_names)
        if known_department_names is not None
        else await org_service.get_department_names(
            tenant_session,
            {primary_department_id, *part_time_department_ids},
        )
    )
    seen: set[UUID] = set()
    for idx, dept_id in enumerate(part_time_department_ids):
        if dept_id == primary_department_id:
            _raise_validation_error(
                ("body", "part_time_department_ids", idx),
                "same_as_primary",
                "兼职部门不能与主部门相同",
            )
        if dept_id in seen:
            _raise_validation_error(
                ("body", "part_time_department_ids", idx),
                "duplicate_department",
                "兼职部门列表不能包含重复部门",
            )
        if dept_id not in dept_names:
            _raise_validation_error(
                ("body", "part_time_department_ids", idx),
                "department_not_found",
                "兼职部门不存在",
            )
        seen.add(dept_id)
    return dept_names


async def _load_visible_member_employee(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    employee_id: UUID,
) -> EmployeeRowData:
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

    return EmployeeRowData(
        id=raw[0],
        account_id=account_id,
        employee_no=employee_no,
        primary_department_id=primary_dept_id,
        display_name=raw[4],
        position=raw[5],
        phone=raw[6],
        version=int(raw[7]),
    )


def _project_employee_created(
    detail: EmployeeDetail,
    *,
    initial_password: str | None,
) -> EmployeeCreatedResponse:
    """在详情显式白名单投影基础上逐字段附加一次性初始密码（严禁字典解包）。"""
    return EmployeeCreatedResponse(
        employee_id=detail.employee_id,
        employee_no=detail.employee_no,
        display_name=detail.display_name,
        username=detail.username,
        email=detail.email,
        phone=detail.phone,
        phone_level=detail.phone_level,
        primary_department=detail.primary_department,
        part_time_departments=detail.part_time_departments,
        position=detail.position,
        roles=detail.roles,
        member_status=detail.member_status,
        last_login_at=detail.last_login_at,
        allowed_actions=detail.allowed_actions,
        role_assignments=detail.role_assignments,
        version=detail.version,
        initial_password=initial_password,
    )


def _resolve_platform_async_engine(platform_session: AsyncSession) -> AsyncEngine:
    bind = platform_session.bind
    if isinstance(bind, AsyncEngine):
        return bind
    if isinstance(bind, AsyncConnection):
        return bind.engine
    raise RuntimeError("无法从平台库会话解析 AsyncEngine 以创建独立补偿会话")


async def _compensate_create_employee_membership(
    ctx: TenantContext,
    platform_session: AsyncSession,
    tenant_session: AsyncSession,
    *,
    account_id: UUID,
    membership_action: Literal["created", "reactivated", "reused"],
    clock: UtcClock,
) -> None:
    """F5 加锁条件跨库补偿：释放原会话后由全新会话对 (p2, t2) 按全局锁序复核员工不存在再回退成员关系。"""
    if tenant_session.in_transaction():
        with contextlib.suppress(Exception):
            await tenant_session.rollback()
    if platform_session.in_transaction():
        with contextlib.suppress(Exception):
            await platform_session.rollback()

    try:
        platform_engine = _resolve_platform_async_engine(platform_session)
        p2_factory = create_platform_session_factory(platform_engine)
        async with (
            p2_factory() as p2,
            open_tenant_provisioning_session(ctx.tenant_id, platform_session=p2) as t2,
        ):
            try:
                await lock_tenant_membership_guard(p2, tenant_id=ctx.tenant_id)
                await p2.execute(
                    select(Tenant)
                    .where(Tenant.id == ctx.tenant_id)
                    .with_for_update(read=True)
                    .execution_options(populate_existing=True)
                )
                await t2.execute(text(f"SET LOCAL lock_timeout = '{TENANT_ADMIN_GUARD_LOCK_TIMEOUT}'"))
                await lock_policy_version(t2)

                locked_membership = await tenants_service.lock_membership(
                    p2,
                    tenant_id=ctx.tenant_id,
                    account_id=account_id,
                )
                emp_exists = (
                    await t2.execute(select(sa.literal(1)).where(Employee.account_id == account_id))
                ).scalar_one_or_none() is not None

                if (
                    emp_exists
                    or locked_membership is None
                    or locked_membership.status is not TenantMembershipStatus.ACTIVE
                    or membership_action == "reused"
                ):
                    await t2.rollback()
                    await p2.rollback()
                    return

                if membership_action == "created":
                    await tenants_service.delete_membership(
                        p2,
                        tenant_id=ctx.tenant_id,
                        account_id=account_id,
                    )
                    compensation = "deleted"
                else:
                    await tenants_service.set_membership_status(
                        p2,
                        locked_membership,
                        status=TenantMembershipStatus.DISABLED,
                        now=read_clock(clock),
                    )
                    compensation = "restored_disabled"

                await record_platform_audit(
                    p2,
                    actor_type=AuditActorType.ACCOUNT,
                    actor_account_id=ctx.account_id,
                    action=AuditAction.MEMBERSHIP_CREATION_COMPENSATED,
                    target_type="tenant_membership",
                    target_id=account_id,
                    outcome=AuditOutcome.ALLOWED,
                    detail={
                        "tenant_id": str(ctx.tenant_id),
                        "account_id": str(account_id),
                        "membership_action": membership_action,
                        "compensation": compensation,
                    },
                )
                await t2.rollback()
                await p2.commit()
            except BaseException:
                if t2.in_transaction():
                    with contextlib.suppress(Exception):
                        await t2.rollback()
                if p2.in_transaction():
                    with contextlib.suppress(Exception):
                        await p2.rollback()
                raise
    except Exception as comp_exc:
        logger.error(
            "新建员工跨库补偿执行失败，孤儿成员关系保留为缺少员工资料状态",
            extra={
                "tenant_id": str(ctx.tenant_id),
                "account_id": str(account_id),
                "membership_action": membership_action,
                "exception_type": type(comp_exc).__qualname__,
            },
        )


async def _run_shielded_create_compensation(
    ctx: TenantContext,
    platform_session: AsyncSession,
    tenant_session: AsyncSession,
    *,
    account_id: UUID,
    membership_action: Literal["created", "reactivated", "reused"],
    clock: UtcClock,
) -> None:
    comp_task = asyncio.create_task(
        _compensate_create_employee_membership(
            ctx,
            platform_session,
            tenant_session,
            account_id=account_id,
            membership_action=membership_action,
            clock=clock,
        ),
        name=f"compensate-create-employee-{ctx.tenant_id}-{account_id}",
    )
    await asyncio.shield(comp_task)


# 写入函数不注册为 AI 工具，签定表禁止 AI 执行员工写入与成员状态变更。
async def create_employee(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    payload: CreateEmployeeRequest,
    clock: UtcClock = utc_now,
) -> EmployeeCreatedResponse:
    """新建员工两库状态机（预锁哈希 -> 平台锁配额 -> 租户锁校验 -> 账号成员 -> 先提平台 -> 后提租户或补偿）。"""
    # S0：在获取任何数据库锁之前完成入参校验与一次性初始密码 Argon2id 哈希计算
    prepared = await _prepare_create_employee_input(payload)

    if tenant_session.in_transaction():
        raise RuntimeError("新建员工必须在租户库事务起点调用：禁止先持有租户库锁再取平台库咨询锁")

    account_id: UUID | None = None
    account_username = ""
    account_email = ""
    account_last_login_at: datetime | None = None
    account_created = False
    membership_action: Literal["created", "reactivated", "reused"] = "created"
    fresh_ctx = ctx
    dept_names: dict[UUID, str] = {}
    s4_attempted = False

    try:
        # S1–S2：按 P -> T 全局锁序预锁目标平台账号（id ASC, FOR SHARE）-> Tenant -> Plan -> policy_version 并实时复核
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=USER_EMPLOYEE_CREATE,
            clock=clock,
            acquire_membership_guard=True,
            lock_plan_for_quota=True,
            extra_account_logins=(
                (prepared.clean_login,)
                if prepared.account_mode == "existing" and prepared.clean_login is not None
                else ()
            ),
        )
        fresh_ctx = guard_res.ctx
        assert guard_res.quota_max_users is not None
        quota_limit = guard_res.quota_max_users

        dept_names = await org_service.get_department_names(
            tenant_session,
            {payload.primary_department_id, *payload.part_time_department_ids},
        )
        if payload.primary_department_id not in dept_names:
            _raise_validation_error(
                ("body", "primary_department_id"),
                "department_not_found",
                "部门不存在",
            )
        if not authorize_record(
            fresh_ctx,
            USER_EMPLOYEE_CREATE,
            domain_id=payload.primary_department_id,
            owner_employee_id=None,
        ):
            raise AppError(ErrorCode.PERMISSION_DENIED, "无权在该主部门下新建员工")

        await _validate_part_time_departments(
            tenant_session,
            primary_department_id=payload.primary_department_id,
            part_time_department_ids=payload.part_time_department_ids,
            known_department_names=dept_names,
        )

        # S3：平台库解析（已在守卫内预锁 FOR SHARE）或创建账号 -> 核对账号与工号未占用 -> 成员锁与配额校验及平台审计
        if prepared.account_mode == "existing":
            assert prepared.clean_login is not None
            lowered_login = prepared.clean_login.lower()
            matched_accounts = sorted(
                (
                    acc
                    for acc in guard_res.prelocked_accounts.values()
                    if acc.username.lower() == lowered_login or acc.email.lower() == lowered_login
                ),
                key=lambda acc: acc.id,
            )
            if len(matched_accounts) != 1 or matched_accounts[0].status is not PlatformAccountStatus.ACTIVE:
                _raise_validation_error(
                    ("body", "account", "login"),
                    "account_not_found",
                    _ACCOUNT_NOT_FOUND_MESSAGE,
                )
            account = matched_accounts[0]
            account_created = False
        else:
            assert prepared.clean_username is not None
            assert prepared.clean_account_display_name is not None
            assert prepared.clean_email is not None
            assert prepared.password_hash is not None
            try:
                account = await platform_service.create_platform_account(
                    platform_session,
                    username=prepared.clean_username,
                    display_name=prepared.clean_account_display_name,
                    email=prepared.clean_email,
                    password_hash=prepared.password_hash,
                    password_change_required=True,
                )
            except AppError as exc:
                raise _remap_platform_account_error(exc) from None
            account_created = True

        account_id = account.id
        account_username = account.username
        account_email = account.email
        account_last_login_at = _as_utc_or_none(account.last_login_at)

        existing_emp_for_account = (
            await tenant_session.execute(select(Employee.id).where(Employee.account_id == account_id))
        ).scalar_one_or_none()
        if existing_emp_for_account is not None:
            _raise_validation_error(("body", "account", "login"), "already_employee", _ALREADY_EMPLOYEE_MESSAGE)

        existing_emp_no = (
            await tenant_session.execute(select(Employee.id).where(Employee.employee_no == prepared.employee_no))
        ).scalar_one_or_none()
        if existing_emp_no is not None:
            _raise_validation_error(("body", "employee_no"), "duplicate_employee_no", _DUPLICATE_EMPLOYEE_NO_MESSAGE)

        now = read_clock(clock)
        membership = await tenants_service.lock_membership(
            platform_session,
            tenant_id=fresh_ctx.tenant_id,
            account_id=account_id,
        )
        if membership is None:
            current_active = await tenants_service.count_active_memberships(
                platform_session,
                tenant_id=fresh_ctx.tenant_id,
            )
            if current_active >= quota_limit:
                _raise_plan_quota_exceeded(limit=quota_limit, current=current_active)
            await tenants_service.create_membership(
                platform_session,
                tenant_id=fresh_ctx.tenant_id,
                account_id=account_id,
                status=TenantMembershipStatus.ACTIVE,
                now=now,
            )
            membership_action = "created"
        elif membership.status is TenantMembershipStatus.DISABLED:
            current_active = await tenants_service.count_active_memberships(
                platform_session,
                tenant_id=fresh_ctx.tenant_id,
            )
            if current_active >= quota_limit:
                _raise_plan_quota_exceeded(limit=quota_limit, current=current_active)
            await tenants_service.set_membership_status(
                platform_session,
                membership,
                status=TenantMembershipStatus.ACTIVE,
                now=now,
            )
            membership_action = "reactivated"
        else:
            membership_action = "reused"

        await record_platform_audit(
            platform_session,
            actor_type=AuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            action=AuditAction.MEMBERSHIP_CREATED,
            target_type="tenant_membership",
            target_id=account_id,
            outcome=AuditOutcome.ALLOWED,
            detail={
                "tenant_id": str(fresh_ctx.tenant_id),
                "account_id": str(account_id),
                "account_created": account_created,
                "membership_action": membership_action,
            },
        )

        # S4：先提交平台库事务（此时租户库仍持有策略版本锁）；一旦进入 commit 即视为需受保护复核补偿状态
        s4_attempted = True
        await platform_session.commit()

        # S5：在同一租户库事务内写入员工资料、兼职部门、操作审计与敏感访问审计并提交
        new_emp = Employee(
            id=uuid4(),
            account_id=account_id,
            employee_type=EmployeeType.MEMBER.value,
            employee_no=prepared.employee_no,
            primary_department_id=payload.primary_department_id,
            display_name=prepared.display_name,
            position=prepared.position,
            phone=prepared.phone,
            version=1,
        )
        tenant_session.add(new_emp)
        await tenant_session.flush()

        for pt_id in payload.part_time_department_ids:
            tenant_session.add(
                EmployeeDepartment(
                    employee_id=new_emp.id,
                    department_id=pt_id,
                )
            )
        if payload.part_time_department_ids:
            await tenant_session.flush()

        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.EMPLOYEE_CREATED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="employee",
            target_id=new_emp.id,
            detail={
                "employee_no": prepared.employee_no,
                "primary_department_id": str(payload.primary_department_id),
                "part_time_department_count": len(payload.part_time_department_ids),
                "account_mode": prepared.account_mode,
                "account_created": account_created,
                "has_phone": prepared.phone is not None,
            },
        )

        emp_row_data = EmployeeRowData(
            id=new_emp.id,
            account_id=account_id,
            employee_no=prepared.employee_no,
            primary_department_id=payload.primary_department_id,
            display_name=prepared.display_name,
            position=prepared.position,
            phone=prepared.phone,
            version=1,
        )
        sorted_pt = tuple(
            sorted(
                (
                    EmployeeDepartmentSummary(department_id=pt_id, name=dept_names[pt_id])
                    for pt_id in payload.part_time_department_ids
                ),
                key=lambda item: (item.name, item.department_id),
            )
        )
        enrichment = EmployeeRowEnrichment(
            account=MemberAccountView(
                username=account_username,
                email=account_email,
                last_login_at=account_last_login_at,
                membership_status=TenantMembershipStatus.ACTIVE,
            ),
            primary_department_name=dept_names[payload.primary_department_id],
            part_time_departments=sorted_pt,
            roles=(),
            role_assignments=(),
        )
        detail = _project_employee_detail(fresh_ctx, emp_row_data, enrichment)
        if detail.phone_level is FieldPolicyLevel.PLAIN and detail.phone is not None:
            await _write_sensitive_viewed_in_tx(
                fresh_ctx,
                tenant_session,
                view="create",
                plain_employee_ids=(detail.employee_id,),
                target_id=detail.employee_id,
            )

        await tenant_session.commit()
    except BaseException as exc:
        if s4_attempted and account_id is not None:
            await _run_shielded_create_compensation(
                fresh_ctx,
                platform_session,
                tenant_session,
                account_id=account_id,
                membership_action=membership_action,
                clock=clock,
            )
            if isinstance(exc, IntegrityError):
                mapped = _map_employee_integrity_error(exc)
                if mapped is not None:
                    raise mapped from exc
            raise
        if tenant_session.in_transaction():
            with contextlib.suppress(Exception):
                await tenant_session.rollback()
        if platform_session.in_transaction():
            with contextlib.suppress(Exception):
                await platform_session.rollback()
        raise

    return _project_employee_created(
        detail,
        initial_password=prepared.initial_password if account_created else None,
    )


# 写入函数不注册为 AI 工具，签定表禁止 AI 执行员工写入与成员状态变更。
async def update_employee(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    employee_id: UUID,
    payload: UpdateEmployeeRequest,
    clock: UtcClock = utc_now,
) -> EmployeeDetail:
    """编辑员工资料（P -> T 守卫锁序 -> 可见性与权限 -> 手机号明文级别 -> 乐观锁版本 -> 无变更或更新审计）。"""
    try:
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=USER_EMPLOYEE_EDIT,
            clock=clock,
        )
        fresh_ctx = guard_res.ctx

        emp_row = await _load_visible_member_employee(fresh_ctx, tenant_session, employee_id)
        if not authorize_record(
            fresh_ctx,
            USER_EMPLOYEE_EDIT,
            domain_id=emp_row.primary_department_id,
            owner_employee_id=emp_row.id,
        ):
            raise AppError(ErrorCode.PERMISSION_DENIED, "无权编辑该员工资料")

        phone_provided = "phone" in payload.model_fields_set
        if phone_provided:
            current_phone_level = field_level(
                fresh_ctx,
                FIELD_EMPLOYEE_PHONE,
                domain_id=emp_row.primary_department_id,
                owner_employee_id=emp_row.id,
            )
            if current_phone_level is not FieldPolicyLevel.PLAIN:
                raise AppError(ErrorCode.PERMISSION_DENIED, "无权修改该员工的手机号")

        if emp_row.version != payload.version:
            raise AppError(
                ErrorCode.OBJECT_VERSION_CONFLICT,
                _EMPLOYEE_CONFLICT_MESSAGE,
                detail={"current_version": emp_row.version},
            )

        clean_employee_no = _normalize_employee_no(payload.employee_no)
        clean_display_name = _normalize_employee_display_name(payload.display_name)
        next_phone = _normalize_phone(payload.phone) if phone_provided else emp_row.phone
        next_position = (
            _normalize_position(payload.position) if "position" in payload.model_fields_set else emp_row.position
        )

        if clean_employee_no != emp_row.employee_no:
            dup_no = (
                await tenant_session.execute(
                    select(Employee.id).where(
                        Employee.employee_no == clean_employee_no,
                        Employee.id != emp_row.id,
                    )
                )
            ).scalar_one_or_none()
            if dup_no is not None:
                _raise_validation_error(
                    ("body", "employee_no"),
                    "duplicate_employee_no",
                    _DUPLICATE_EMPLOYEE_NO_MESSAGE,
                )

        await _validate_part_time_departments(
            tenant_session,
            primary_department_id=emp_row.primary_department_id,
            part_time_department_ids=payload.part_time_department_ids,
        )

        old_pt_ids = frozenset(
            (
                await tenant_session.execute(
                    select(EmployeeDepartment.department_id).where(EmployeeDepartment.employee_id == emp_row.id)
                )
            )
            .scalars()
            .all()
        )
        new_pt_ids = frozenset(payload.part_time_department_ids)

        if (
            clean_employee_no == emp_row.employee_no
            and clean_display_name == emp_row.display_name
            and next_position == emp_row.position
            and next_phone == emp_row.phone
            and new_pt_ids == old_pt_ids
        ):
            enrichments = await _enrich_employee_rows(
                fresh_ctx,
                tenant_session,
                platform_session,
                (emp_row,),
                include_assignments=True,
            )
            detail = _project_employee_detail(fresh_ctx, emp_row, enrichments[emp_row.id])
            await tenant_session.rollback()
            await platform_session.rollback()
            if detail.phone_level is FieldPolicyLevel.PLAIN and detail.phone is not None:
                await _commit_sensitive_viewed_audit(
                    fresh_ctx,
                    platform_session,
                    view="update",
                    plain_employee_ids=(detail.employee_id,),
                    target_id=detail.employee_id,
                    clock=clock,
                )
            return detail

        now = read_clock(clock)
        updated_ver = (
            await tenant_session.execute(
                sa.update(Employee)
                .where(Employee.id == emp_row.id, Employee.version == payload.version)
                .values(
                    employee_no=clean_employee_no,
                    display_name=clean_display_name,
                    position=next_position,
                    phone=next_phone,
                    version=Employee.version + 1,
                    updated_at=now,
                )
                .returning(Employee.version)
            )
        ).scalar_one_or_none()
        if updated_ver is None:
            latest_ver = (
                await tenant_session.execute(select(Employee.version).where(Employee.id == emp_row.id))
            ).scalar_one_or_none()
            raise AppError(
                ErrorCode.OBJECT_VERSION_CONFLICT,
                _EMPLOYEE_CONFLICT_MESSAGE,
                detail={"current_version": int(latest_ver) if latest_ver is not None else emp_row.version},
            )

        pt_changed = new_pt_ids != old_pt_ids
        if pt_changed:
            removed_pts = old_pt_ids - new_pt_ids
            added_pts = new_pt_ids - old_pt_ids
            if removed_pts:
                await tenant_session.execute(
                    delete(EmployeeDepartment).where(
                        EmployeeDepartment.employee_id == emp_row.id,
                        EmployeeDepartment.department_id.in_(removed_pts),
                    )
                )
            for pt_id in added_pts:
                tenant_session.add(
                    EmployeeDepartment(
                        employee_id=emp_row.id,
                        department_id=pt_id,
                    )
                )
            await tenant_session.flush()

        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.EMPLOYEE_UPDATED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="employee",
            target_id=emp_row.id,
            detail={
                "employee_no_from": emp_row.employee_no,
                "employee_no_to": clean_employee_no,
                "display_name_from": emp_row.display_name,
                "display_name_to": clean_display_name,
                "position_from": emp_row.position,
                "position_to": next_position,
                "part_time_departments_changed": pt_changed,
                "phone_changed": next_phone != emp_row.phone,
            },
        )

        updated_row = EmployeeRowData(
            id=emp_row.id,
            account_id=emp_row.account_id,
            employee_no=clean_employee_no,
            primary_department_id=emp_row.primary_department_id,
            display_name=clean_display_name,
            position=next_position,
            phone=next_phone,
            version=int(updated_ver),
        )
        enrichments = await _enrich_employee_rows(
            fresh_ctx,
            tenant_session,
            platform_session,
            (updated_row,),
            include_assignments=True,
        )
        detail = _project_employee_detail(fresh_ctx, updated_row, enrichments[updated_row.id])
        if detail.phone_level is FieldPolicyLevel.PLAIN and detail.phone is not None:
            await _write_sensitive_viewed_in_tx(
                fresh_ctx,
                tenant_session,
                view="update",
                plain_employee_ids=(detail.employee_id,),
                target_id=detail.employee_id,
            )
        await tenant_session.commit()
        await platform_session.rollback()
        return detail
    except BaseException as exc:
        if tenant_session.in_transaction():
            with contextlib.suppress(Exception):
                await tenant_session.rollback()
        if platform_session.in_transaction():
            with contextlib.suppress(Exception):
                await platform_session.rollback()
        if isinstance(exc, IntegrityError):
            mapped = _map_employee_integrity_error(exc)
            if mapped is not None:
                raise mapped from exc
        raise


async def _validate_and_authorize_transfer(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    *,
    employee_id: UUID,
    to_department_id: UUID,
    expected_version: int | None,
) -> EmployeeRowData:
    """统一执行调岗与调岗预览的前置校验顺序（含目标主部门域读权限复核）。"""
    emp_row = await _load_visible_member_employee(ctx, tenant_session, employee_id)

    if not authorize_record(
        ctx,
        USER_EMPLOYEE_EDIT,
        domain_id=emp_row.primary_department_id,
        owner_employee_id=emp_row.id,
    ):
        raise AppError(ErrorCode.PERMISSION_DENIED, "无权调动该员工")

    if not await org_service.department_exists(tenant_session, to_department_id):
        _raise_validation_error(
            ("body", "to_department_id"),
            "department_not_found",
            "目标部门不存在",
        )

    if not authorize_record(
        ctx,
        USER_EMPLOYEE_EDIT,
        domain_id=to_department_id,
        owner_employee_id=None,
    ):
        raise AppError(ErrorCode.PERMISSION_DENIED, "无目标部门的员工编辑权限")

    if not authorize_record(
        ctx,
        USER_EMPLOYEE_READ,
        domain_id=to_department_id,
        owner_employee_id=emp_row.id,
    ):
        raise AppError(ErrorCode.PERMISSION_DENIED, _TRANSFER_TARGET_READ_DENIED_MESSAGE)

    if expected_version is not None and emp_row.version != expected_version:
        raise AppError(
            ErrorCode.OBJECT_VERSION_CONFLICT,
            _EMPLOYEE_CONFLICT_MESSAGE,
            detail={"current_version": emp_row.version},
        )

    if to_department_id == emp_row.primary_department_id:
        _raise_validation_error(
            ("body", "to_department_id"),
            "same_department",
            "目标部门与当前主部门相同",
        )

    return emp_row


# 写入函数不注册为 AI 工具，签定表禁止 AI 执行员工写入与成员状态变更。
async def preview_employee_transfer(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    employee_id: UUID,
    payload: PreviewEmployeeTransferRequest,
    clock: UtcClock = utc_now,
) -> PreviewEmployeeTransferResponse:
    """预览员工跨部门调岗影响：按 P -> T 锁序校验原/目标部门域读写权限并返回原主部门域角色分配及默认回收配置。"""
    try:
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=USER_EMPLOYEE_EDIT,
            clock=clock,
        )
        fresh_ctx = guard_res.ctx

        emp_row = await _validate_and_authorize_transfer(
            fresh_ctx,
            tenant_session,
            employee_id=employee_id,
            to_department_id=payload.to_department_id,
            expected_version=None,
        )

        assign_rows = (
            await tenant_session.execute(
                select(
                    EmployeeRoleAssignment.id,
                    EmployeeRoleAssignment.role_id,
                    Role.name,
                    EmployeeRoleAssignment.department_id,
                    Department.name,
                )
                .join(Role, Role.id == EmployeeRoleAssignment.role_id)
                .join(Department, Department.id == EmployeeRoleAssignment.department_id)
                .where(
                    EmployeeRoleAssignment.employee_id == emp_row.id,
                    EmployeeRoleAssignment.department_id == emp_row.primary_department_id,
                )
            )
        ).all()
        roles_to_revoke = sorted(
            (
                EmployeeRoleAssignmentItem(
                    assignment_id=row[0],
                    role=EmployeeRoleSummary(role_id=row[1], name=row[2]),
                    department=EmployeeDepartmentSummary(department_id=row[3], name=row[4]),
                )
                for row in assign_rows
            ),
            key=lambda item: (item.role.name, item.department.name, item.assignment_id),
        )
        revoke_default = get_tenant_config_value(USERS_TRANSFER_REVOKE_OLD_ROLES_KEY, fresh_ctx.tenant_id)
        if not isinstance(revoke_default, bool):
            raise TypeError(f"配置项 {USERS_TRANSFER_REVOKE_OLD_ROLES_KEY} 必须为布尔值")

        await tenant_session.rollback()
        await platform_session.rollback()
        return PreviewEmployeeTransferResponse(
            roles_to_revoke=roles_to_revoke,
            revoke_by_default=revoke_default,
        )
    except BaseException:
        if tenant_session.in_transaction():
            with contextlib.suppress(Exception):
                await tenant_session.rollback()
        if platform_session.in_transaction():
            with contextlib.suppress(Exception):
                await platform_session.rollback()
        raise


# 写入函数不注册为 AI 工具，签定表禁止 AI 执行员工写入与成员状态变更。
async def transfer_employee(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    publisher: PolicyChangePublisher,
    employee_id: UUID,
    payload: TransferEmployeeRequest,
    clock: UtcClock = utc_now,
) -> EmployeeDetail:
    """执行员工跨部门调岗：可选回收原主部门域角色分配（防末位管理员归零并递增策略版本），自动清理同目标兼职。"""
    if tenant_session.in_transaction():
        raise RuntimeError("员工调岗必须在租户库事务起点调用")

    try:
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=USER_EMPLOYEE_EDIT,
            clock=clock,
            count_admins=payload.revoke_old_roles,
        )
        fresh_ctx = guard_res.ctx

        emp_row = await _validate_and_authorize_transfer(
            fresh_ctx,
            tenant_session,
            employee_id=employee_id,
            to_department_id=payload.to_department_id,
            expected_version=payload.version,
        )

        revoked_assignment_count = 0
        proj_ctx = fresh_ctx
        if payload.revoke_old_roles:
            assert guard_res.available_admins is not None
            old_primary_assignment_ids = frozenset(
                (
                    await tenant_session.execute(
                        select(EmployeeRoleAssignment.id).where(
                            EmployeeRoleAssignment.employee_id == emp_row.id,
                            EmployeeRoleAssignment.department_id == emp_row.primary_department_id,
                        )
                    )
                )
                .scalars()
                .all()
            )
            ensure_tenant_admin_remains(
                guard_res.available_admins,
                excluded_assignment_ids=old_primary_assignment_ids,
            )
            revoked_assignment_count = len(old_primary_assignment_ids)

            if old_primary_assignment_ids:
                await tenant_session.execute(
                    delete(EmployeeRoleAssignment).where(EmployeeRoleAssignment.id.in_(old_primary_assignment_ids))
                )
                if emp_row.id == fresh_ctx.employee_id:
                    proj_ctx = await refresh_tenant_grants(
                        fresh_ctx,
                        tenant_session,
                        platform_session=platform_session,
                    )
                    if not authorize_record(
                        proj_ctx,
                        USER_EMPLOYEE_READ,
                        domain_id=payload.to_department_id,
                        owner_employee_id=emp_row.id,
                    ):
                        raise AppError(ErrorCode.PERMISSION_DENIED, _TRANSFER_TARGET_READ_DENIED_MESSAGE)

        pt_exists = (
            await tenant_session.execute(
                select(sa.literal(1)).where(
                    EmployeeDepartment.employee_id == emp_row.id,
                    EmployeeDepartment.department_id == payload.to_department_id,
                )
            )
        ).scalar_one_or_none() is not None
        if pt_exists:
            await tenant_session.execute(
                delete(EmployeeDepartment).where(
                    EmployeeDepartment.employee_id == emp_row.id,
                    EmployeeDepartment.department_id == payload.to_department_id,
                )
            )

        now = read_clock(clock)
        updated_ver = (
            await tenant_session.execute(
                sa.update(Employee)
                .where(Employee.id == emp_row.id, Employee.version == payload.version)
                .values(
                    primary_department_id=payload.to_department_id,
                    version=Employee.version + 1,
                    updated_at=now,
                )
                .returning(Employee.version)
            )
        ).scalar_one_or_none()
        if updated_ver is None:
            latest_ver = (
                await tenant_session.execute(select(Employee.version).where(Employee.id == emp_row.id))
            ).scalar_one_or_none()
            raise AppError(
                ErrorCode.OBJECT_VERSION_CONFLICT,
                _EMPLOYEE_CONFLICT_MESSAGE,
                detail={"current_version": int(latest_ver) if latest_ver is not None else emp_row.version},
            )

        if payload.revoke_old_roles:
            await bump_policy_version(
                tenant_session,
                tenant_id=fresh_ctx.tenant_id,
                publisher=publisher,
            )

        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.EMPLOYEE_TRANSFERRED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="employee",
            target_id=emp_row.id,
            detail={
                "from_department_id": str(emp_row.primary_department_id),
                "to_department_id": str(payload.to_department_id),
                "revoke_old_roles": payload.revoke_old_roles,
                "revoked_assignment_count": revoked_assignment_count,
                "removed_from_part_time": pt_exists,
            },
        )

        updated_row = EmployeeRowData(
            id=emp_row.id,
            account_id=emp_row.account_id,
            employee_no=emp_row.employee_no,
            primary_department_id=payload.to_department_id,
            display_name=emp_row.display_name,
            position=emp_row.position,
            phone=emp_row.phone,
            version=int(updated_ver),
        )
        enrichments = await _enrich_employee_rows(
            proj_ctx,
            tenant_session,
            platform_session,
            (updated_row,),
            include_assignments=True,
        )
        detail = _project_employee_detail(proj_ctx, updated_row, enrichments[updated_row.id])
        if detail.phone_level is FieldPolicyLevel.PLAIN and detail.phone is not None:
            await _write_sensitive_viewed_in_tx(
                proj_ctx,
                tenant_session,
                view="transfer",
                plain_employee_ids=(detail.employee_id,),
                target_id=detail.employee_id,
            )

        # 先提交租户库使变更可见，再提交/回滚平台库释放 K_tenant / Tenant FOR SHARE
        await tenant_session.commit()
        if payload.revoke_old_roles:
            await platform_session.commit()
        else:
            await platform_session.rollback()
        return detail
    except BaseException:
        if tenant_session.in_transaction():
            with contextlib.suppress(Exception):
                await tenant_session.rollback()
        if platform_session.in_transaction():
            with contextlib.suppress(Exception):
                await platform_session.rollback()
        raise


# 写入函数不注册为 AI 工具，签定表禁止 AI 执行员工写入与成员状态变更。
async def disable_employee(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    employee_id: UUID,
    clock: UtcClock = utc_now,
) -> EmployeeListItem:
    """停用员工在本租户的成员关系：禁止停用本人、防末位管理员归零、对目标账号加 FOR SHARE 并同事务撤销本租户会话。"""
    if tenant_session.in_transaction():
        raise RuntimeError("停用员工成员关系必须在租户库事务起点调用")

    try:
        # 预读目标员工不可变 account_id 并立即回滚，确保进入守卫时严格按 PlatformAccount -> Tenant 顺序加锁
        pre_account_id = (
            await tenant_session.execute(
                select(Employee.account_id).where(
                    Employee.id == employee_id,
                    Employee.employee_type == EmployeeType.MEMBER.value,
                )
            )
        ).scalar_one_or_none()
        await tenant_session.rollback()

        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=USER_EMPLOYEE_UPDATE_STATUS,
            clock=clock,
            count_admins=True,
            extra_account_ids=(pre_account_id,) if pre_account_id is not None else (),
        )
        fresh_ctx = guard_res.ctx
        assert guard_res.available_admins is not None

        emp_row = await _load_visible_member_employee(fresh_ctx, tenant_session, employee_id)
        if not authorize_record(
            fresh_ctx,
            USER_EMPLOYEE_UPDATE_STATUS,
            domain_id=emp_row.primary_department_id,
            owner_employee_id=emp_row.id,
        ):
            raise AppError(ErrorCode.PERMISSION_DENIED, "无权变更该员工的成员状态")

        if emp_row.id == fresh_ctx.employee_id:
            _raise_validation_error(
                ("path", "employee_id"),
                "cannot_disable_self",
                "不能停用本人在本租户的成员关系",
            )

        # 目标平台账号已在守卫内早于 Tenant FOR SHARE 按 id ASC 预加 FOR SHARE，与并发 enterTenant 严格串行化（INV-21）
        locked_account = guard_res.prelocked_accounts.get(emp_row.account_id)
        if locked_account is None:
            raise RuntimeError(
                f"租户 {fresh_ctx.tenant_id} 员工 {emp_row.id} 关联的平台账号 {emp_row.account_id} 不存在"
            )

        membership = await tenants_service.lock_membership(
            platform_session,
            tenant_id=fresh_ctx.tenant_id,
            account_id=emp_row.account_id,
        )
        if membership is None:
            raise RuntimeError(
                f"租户 {fresh_ctx.tenant_id} 员工 {emp_row.id}（账号 {emp_row.account_id}）缺少对应的平台成员关系记录"
            )

        if membership.status is TenantMembershipStatus.DISABLED:
            enrichments = await _enrich_employee_rows(
                fresh_ctx,
                tenant_session,
                platform_session,
                (emp_row,),
                include_assignments=False,
            )
            item = project_employee_row(fresh_ctx, emp_row, enrichments[emp_row.id])
            await tenant_session.rollback()
            await platform_session.rollback()
            if item.phone_level is FieldPolicyLevel.PLAIN and item.phone is not None:
                await _commit_sensitive_viewed_audit(
                    fresh_ctx,
                    platform_session,
                    view="status",
                    plain_employee_ids=(item.employee_id,),
                    target_id=item.employee_id,
                    clock=clock,
                )
            return item

        ensure_tenant_admin_remains(guard_res.available_admins, removed_account_ids={emp_row.account_id})

        now = read_clock(clock)
        await tenants_service.set_membership_status(
            platform_session,
            membership,
            status=TenantMembershipStatus.DISABLED,
            now=now,
        )
        revoked_count = await session_service.revoke_tenant_sessions(
            platform_session,
            tenant_id=fresh_ctx.tenant_id,
            account_id=emp_row.account_id,
            include_support_sessions=False,
            reason=_MEMBERSHIP_DISABLED_REASON,
            revoked_at=now,
        )
        await revoke_grantor_support_sessions(
            platform_session,
            tenant_id=fresh_ctx.tenant_id,
            grantor_account_id=emp_row.account_id,
            revoked_at=now,
        )
        await record_platform_audit(
            platform_session,
            actor_type=AuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            action=AuditAction.MEMBERSHIP_STATUS_CHANGED,
            target_type="tenant_membership",
            target_id=emp_row.account_id,
            outcome=AuditOutcome.ALLOWED,
            detail={
                "tenant_id": str(fresh_ctx.tenant_id),
                "account_id": str(emp_row.account_id),
                "from_status": TenantMembershipStatus.ACTIVE.value,
                "to_status": TenantMembershipStatus.DISABLED.value,
            },
        )

        enrichments = await _enrich_employee_rows(
            fresh_ctx,
            tenant_session,
            platform_session,
            (emp_row,),
            include_assignments=False,
        )
        item = project_employee_row(fresh_ctx, emp_row, enrichments[emp_row.id])

        # 先提交权威平台库事务（含成员状态停用、会话撤销与平台审计），杜绝虚假租户审计
        await platform_session.commit()

        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.EMPLOYEE_STATUS_CHANGED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="employee",
            target_id=emp_row.id,
            detail={
                "account_id": str(emp_row.account_id),
                "from_status": TenantMembershipStatus.ACTIVE.value,
                "to_status": TenantMembershipStatus.DISABLED.value,
                "revoked_session_count": revoked_count,
            },
        )
        if item.phone_level is FieldPolicyLevel.PLAIN and item.phone is not None:
            await _write_sensitive_viewed_in_tx(
                fresh_ctx,
                tenant_session,
                view="status",
                plain_employee_ids=(item.employee_id,),
                target_id=item.employee_id,
            )
        await tenant_session.commit()
        return item
    except BaseException:
        if tenant_session.in_transaction():
            with contextlib.suppress(Exception):
                await tenant_session.rollback()
        if platform_session.in_transaction():
            with contextlib.suppress(Exception):
                await platform_session.rollback()
        raise


# 写入函数不注册为 AI 工具，签定表禁止 AI 执行员工写入与成员状态变更。
async def enable_employee(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    employee_id: UUID,
    clock: UtcClock = utc_now,
) -> EmployeeListItem:
    """启用员工在本租户的成员关系：在 K_tenant 与套餐锁保护下校验用户数上限并同步记录双库审计。"""
    if tenant_session.in_transaction():
        raise RuntimeError("启用员工成员关系必须在租户库事务起点调用")

    try:
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=USER_EMPLOYEE_UPDATE_STATUS,
            clock=clock,
            acquire_membership_guard=True,
            lock_plan_for_quota=True,
        )
        fresh_ctx = guard_res.ctx
        assert guard_res.quota_max_users is not None
        quota_limit = guard_res.quota_max_users

        emp_row = await _load_visible_member_employee(fresh_ctx, tenant_session, employee_id)
        if not authorize_record(
            fresh_ctx,
            USER_EMPLOYEE_UPDATE_STATUS,
            domain_id=emp_row.primary_department_id,
            owner_employee_id=emp_row.id,
        ):
            raise AppError(ErrorCode.PERMISSION_DENIED, "无权变更该员工的成员状态")

        membership = await tenants_service.lock_membership(
            platform_session,
            tenant_id=fresh_ctx.tenant_id,
            account_id=emp_row.account_id,
        )
        if membership is None:
            raise RuntimeError(
                f"租户 {fresh_ctx.tenant_id} 员工 {emp_row.id}（账号 {emp_row.account_id}）缺少对应的平台成员关系记录"
            )

        if membership.status is TenantMembershipStatus.ACTIVE:
            enrichments = await _enrich_employee_rows(
                fresh_ctx,
                tenant_session,
                platform_session,
                (emp_row,),
                include_assignments=False,
            )
            item = project_employee_row(fresh_ctx, emp_row, enrichments[emp_row.id])
            await tenant_session.rollback()
            await platform_session.rollback()
            if item.phone_level is FieldPolicyLevel.PLAIN and item.phone is not None:
                await _commit_sensitive_viewed_audit(
                    fresh_ctx,
                    platform_session,
                    view="status",
                    plain_employee_ids=(item.employee_id,),
                    target_id=item.employee_id,
                    clock=clock,
                )
            return item

        current_active = await tenants_service.count_active_memberships(
            platform_session,
            tenant_id=fresh_ctx.tenant_id,
        )
        if current_active >= quota_limit:
            _raise_plan_quota_exceeded(limit=quota_limit, current=current_active)

        now = read_clock(clock)
        await tenants_service.set_membership_status(
            platform_session,
            membership,
            status=TenantMembershipStatus.ACTIVE,
            now=now,
        )
        await record_platform_audit(
            platform_session,
            actor_type=AuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            action=AuditAction.MEMBERSHIP_STATUS_CHANGED,
            target_type="tenant_membership",
            target_id=emp_row.account_id,
            outcome=AuditOutcome.ALLOWED,
            detail={
                "tenant_id": str(fresh_ctx.tenant_id),
                "account_id": str(emp_row.account_id),
                "from_status": TenantMembershipStatus.DISABLED.value,
                "to_status": TenantMembershipStatus.ACTIVE.value,
            },
        )

        enrichments = await _enrich_employee_rows(
            fresh_ctx,
            tenant_session,
            platform_session,
            (emp_row,),
            include_assignments=False,
        )
        item = project_employee_row(fresh_ctx, emp_row, enrichments[emp_row.id])

        await platform_session.commit()

        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.EMPLOYEE_STATUS_CHANGED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="employee",
            target_id=emp_row.id,
            detail={
                "account_id": str(emp_row.account_id),
                "from_status": TenantMembershipStatus.DISABLED.value,
                "to_status": TenantMembershipStatus.ACTIVE.value,
                "revoked_session_count": 0,
            },
        )
        if item.phone_level is FieldPolicyLevel.PLAIN and item.phone is not None:
            await _write_sensitive_viewed_in_tx(
                fresh_ctx,
                tenant_session,
                view="status",
                plain_employee_ids=(item.employee_id,),
                target_id=item.employee_id,
            )
        await tenant_session.commit()
        return item
    except BaseException:
        if tenant_session.in_transaction():
            with contextlib.suppress(Exception):
                await tenant_session.rollback()
        if platform_session.in_transaction():
            with contextlib.suppress(Exception):
                await platform_session.rollback()
        raise


EMPLOYEE_EXPORT_SOURCE_KEY: Final[str] = "users.employees"
_EMPLOYEE_EXPORT_COLUMNS: Final[tuple[exports_service.ExportColumnSpec, ...]] = (
    exports_service.ExportColumnSpec(key="employee_no", header="工号"),
    exports_service.ExportColumnSpec(key="display_name", header="姓名"),
    exports_service.ExportColumnSpec(key="username", header="登录账号"),
    exports_service.ExportColumnSpec(key="email", header="邮箱"),
    exports_service.ExportColumnSpec(key="phone", header="手机号"),
    exports_service.ExportColumnSpec(key="primary_department", header="主部门"),
    exports_service.ExportColumnSpec(key="part_time_departments", header="兼职部门"),
    exports_service.ExportColumnSpec(key="position", header="岗位"),
    exports_service.ExportColumnSpec(key="roles", header="角色"),
    exports_service.ExportColumnSpec(key="member_status", header="成员状态"),
    exports_service.ExportColumnSpec(key="last_login_at", header="最后登录时间"),
)


def _employee_item_to_export_row(item: EmployeeListItem) -> exports_service.ExportRowRecord:
    status_label = "正常" if item.member_status is TenantMembershipStatus.ACTIVE else "已停用"
    login_str = (
        item.last_login_at.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S UTC") if item.last_login_at is not None else ""
    )
    cells = (
        item.employee_no,
        item.display_name,
        item.username,
        item.email,
        item.phone or "",
        item.primary_department.name,
        "、".join(d.name for d in item.part_time_departments),
        item.position or "",
        "、".join(r.name for r in item.roles),
        status_label,
        login_str,
    )
    return exports_service.ExportRowRecord(
        object_id=item.employee_id,
        domain_id=item.primary_department.department_id,
        cells=cells,
        field_levels={FIELD_EMPLOYEE_PHONE: item.phone_level},
    )


class EmployeeExportDataSource:
    """受限员工正式导出数据源实现：100% 复用列表筛选、排序、跨库补齐与逐行字段策略函数。"""

    @property
    def source_key(self) -> str:
        return EMPLOYEE_EXPORT_SOURCE_KEY

    @property
    def read_permission(self) -> str:
        return USER_EMPLOYEE_READ

    @property
    def export_permission(self) -> str:
        return USER_EMPLOYEE_EXPORT

    @property
    def default_file_stem(self) -> str:
        return "员工列表"

    @property
    def ascii_fallback_filename(self) -> str:
        return "employees.xlsx"

    @property
    def columns(self) -> tuple[exports_service.ExportColumnSpec, ...]:
        return _EMPLOYEE_EXPORT_COLUMNS

    @property
    def field_keys(self) -> tuple[str, ...]:
        return (FIELD_EMPLOYEE_PHONE,)

    def normalize_query(self, query: ListEmployeesQuery) -> dict[str, object]:
        dumped: dict[str, object] = query.model_dump(mode="json")
        return dumped

    def parse_query(self, raw: Mapping[str, object]) -> ListEmployeesQuery:
        return ListEmployeesQuery.model_validate(dict(raw))

    async def has_any_export_domain(
        self,
        ctx: TenantContext,
        tenant_session: AsyncSession,
    ) -> bool:
        if ctx.is_support_session:
            return False
        if allowed_domains(ctx, USER_EMPLOYEE_READ) & allowed_domains(ctx, USER_EMPLOYEE_EXPORT):
            return True
        caller_primary_dept = (
            await tenant_session.execute(
                select(Employee.primary_department_id).where(
                    Employee.id == ctx.employee_id,
                    Employee.employee_type == EmployeeType.MEMBER.value,
                )
            )
        ).scalar_one_or_none()
        if caller_primary_dept is None:
            return False
        return authorize_record(
            ctx,
            USER_EMPLOYEE_READ,
            domain_id=caller_primary_dept,
            owner_employee_id=ctx.employee_id,
        ) and authorize_record(
            ctx,
            USER_EMPLOYEE_EXPORT,
            domain_id=caller_primary_dept,
            owner_employee_id=ctx.employee_id,
        )

    async def count_eligible_rows(
        self,
        ctx: TenantContext,
        tenant_session: AsyncSession,
        platform_session: AsyncSession,
        query: ListEmployeesQuery,
        *,
        scope: ExportScope,
    ) -> int:
        if scope is ExportScope.CURRENT_PAGE:
            page_resp = await _fetch_employee_page_in_snapshot(
                ctx,
                tenant_session,
                platform_session,
                query,
                permission_codes=(USER_EMPLOYEE_READ,),
            )
            return sum(
                1
                for item in page_resp.items
                if authorize_record(
                    ctx,
                    USER_EMPLOYEE_EXPORT,
                    domain_id=item.primary_department.department_id,
                    owner_employee_id=item.employee_id,
                )
            )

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
            permission_codes=(USER_EMPLOYEE_READ, USER_EMPLOYEE_EXPORT),
        )
        count_val = (await tenant_session.execute(select(func.count(Employee.id)).where(filter_clause))).scalar_one()
        return int(count_val)

    async def fetch_eligible_rows_batch(
        self,
        ctx: TenantContext,
        tenant_session: AsyncSession,
        platform_session: AsyncSession,
        query: ListEmployeesQuery,
        *,
        scope: ExportScope,
        batch_offset: int,
        batch_limit: int,
    ) -> list[exports_service.ExportRowRecord]:
        if scope is ExportScope.CURRENT_PAGE:
            if batch_offset > 0:
                return []
            page_resp = await _fetch_employee_page_in_snapshot(
                ctx,
                tenant_session,
                platform_session,
                query,
                permission_codes=(USER_EMPLOYEE_READ,),
            )
            return [
                _employee_item_to_export_row(item)
                for item in page_resp.items
                if authorize_record(
                    ctx,
                    USER_EMPLOYEE_EXPORT,
                    domain_id=item.primary_department.department_id,
                    owner_employee_id=item.employee_id,
                )
            ]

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
            permission_codes=(USER_EMPLOYEE_READ, USER_EMPLOYEE_EXPORT),
        )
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
            .cte("export_filtered")
        )
        sort_exprs = _build_sort_expressions(filtered_cte, query.sort)
        stmt = (
            select(
                filtered_cte.c.id,
                filtered_cte.c.account_id,
                filtered_cte.c.employee_no,
                filtered_cte.c.primary_department_id,
                filtered_cte.c.display_name,
                filtered_cte.c.position,
                filtered_cte.c.phone,
                filtered_cte.c.version,
            )
            .order_by(*sort_exprs)
            .offset(batch_offset)
            .limit(batch_limit)
        )
        raw_rows = (await tenant_session.execute(stmt)).all()
        if not raw_rows:
            return []

        batch_rows: list[EmployeeRowData] = []
        for raw in raw_rows:
            emp_id, account_id, emp_no, primary_dept_id = raw[0], raw[1], raw[2], raw[3]
            if account_id is None or emp_no is None or primary_dept_id is None:
                raise RuntimeError(f"正式成员员工记录 {emp_id} 违反非空契约")
            batch_rows.append(
                EmployeeRowData(
                    id=emp_id,
                    account_id=account_id,
                    employee_no=emp_no,
                    primary_department_id=primary_dept_id,
                    display_name=raw[4],
                    position=raw[5],
                    phone=raw[6],
                    version=int(raw[7]),
                )
            )

        enrichments = await _enrich_employee_rows(
            ctx,
            tenant_session,
            platform_session,
            batch_rows,
            include_assignments=False,
        )
        return [_employee_item_to_export_row(project_employee_row(ctx, row, enrichments[row.id])) for row in batch_rows]

    async def load_live_objects_by_ids(
        self,
        tenant_session: AsyncSession,
        object_ids: Sequence[UUID],
    ) -> dict[UUID, exports_service.ExportObjectLiveState]:
        if not object_ids:
            return {}
        id_array = sa.cast(list(object_ids), ARRAY(PG_UUID(as_uuid=True)))
        rows = (
            await tenant_session.execute(
                select(Employee.id, Employee.primary_department_id).where(
                    Employee.employee_type == EmployeeType.MEMBER.value,
                    Employee.id == sa.any_(id_array),
                )
            )
        ).all()
        return {
            emp_id: exports_service.ExportObjectLiveState(object_id=emp_id, domain_id=dept_id)
            for emp_id, dept_id in rows
            if dept_id is not None
        }


EMPLOYEE_EXPORT_DATA_SOURCE: Final[EmployeeExportDataSource] = EmployeeExportDataSource()
exports_service.register_export_data_source(EMPLOYEE_EXPORT_DATA_SOURCE)


# 不注册为 AI 工具：签定表禁止 AI 触发正式文件导出。
async def create_employee_export(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    payload: CreateEmployeeExportRequest,
    storage_root: Path,
    clock: UtcClock = utc_now,
) -> tuple[int, ExportJobResponse]:
    """创建受限员工正式导出任务（委托 exports.service 统一执行资格分流与水印文件生成）。"""
    return await exports_service.create_export(
        ctx,
        tenant_session,
        platform_session,
        source=EMPLOYEE_EXPORT_DATA_SOURCE,
        scope=payload.scope,
        query=payload.query,
        storage_root=storage_root,
        clock=clock,
    )


# 不注册为 AI 工具：导出任务状态仅供发起人前端轮询下载进度。
async def get_employee_export(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    *,
    export_id: UUID,
) -> ExportJobResponse:
    """查询本人发起的受限员工导出任务状态。"""
    aligned_ctx = await align_read_grants_to_snapshot(ctx, tenant_session)
    if not has_permission_anywhere(aligned_ctx, USER_EMPLOYEE_EXPORT):
        raise AppError(ErrorCode.PERMISSION_DENIED, "无权执行此操作")
    return await exports_service.get_export_job(
        aligned_ctx,
        tenant_session,
        source_key=EMPLOYEE_EXPORT_SOURCE_KEY,
        export_id=export_id,
    )


# 不注册为 AI 工具：导出文件下载需逐行实时复核权限并经文件模块统一下载出口返回二进制文件。
async def retry_employee_export(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    export_id: UUID,
    clock: UtcClock = utc_now,
) -> ExportJobResponse:
    """手动重试失败且可重试的员工异步导出任务（仅本人 + 本租户，否则 NOT_FOUND）。"""
    return await exports_service.retry_export_job(
        ctx,
        tenant_session,
        platform_session,
        source_key=EMPLOYEE_EXPORT_SOURCE_KEY,
        export_id=export_id,
        clock=clock,
    )


async def download_employee_export(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    export_id: UUID,
    storage_root: Path,
    delivery_mode: FileDeliveryMode = FileDeliveryMode.DIRECT,
    clock: UtcClock = utc_now,
) -> Response:
    """逐行对称复核当前授权后下载本人发起的员工导出 .xlsx 文件。"""
    return await exports_service.download_export_file(
        ctx,
        tenant_session,
        platform_session,
        source=EMPLOYEE_EXPORT_DATA_SOURCE,
        export_id=export_id,
        storage_root=storage_root,
        delivery_mode=delivery_mode,
        clock=clock,
    )


@dataclass(frozen=True, slots=True)
class MyEmployeeDepartmentSnapshot:
    """个人中心员工所属部门摘要。"""

    department_id: UUID
    name: str


@dataclass(frozen=True, slots=True)
class MyEmployeeRoleAssignmentSnapshot:
    """个人中心员工角色与生效部门域摘要。"""

    role_id: UUID
    role_name: str
    department_id: UUID
    department_name: str


@dataclass(frozen=True, slots=True)
class MyEmployeeProfileSnapshot:
    """个人中心只读本人员工资料快照（本人手机号原文，不经他人字段策略、不写 sensitive_viewed）。"""

    employee_no: str
    display_name: str
    primary_department: MyEmployeeDepartmentSnapshot | None
    part_time_departments: list[MyEmployeeDepartmentSnapshot]
    position: str | None
    phone: str | None
    role_assignments: list[MyEmployeeRoleAssignmentSnapshot]


# 签定为禁止 AI 调用：仅用于个人中心读取本人租户员工资料（含本人手机号原文查阅权）。
async def get_my_employee_profile(
    tenant_session: AsyncSession,
    *,
    account_id: UUID,
    now: datetime | None = None,
) -> MyEmployeeProfileSnapshot | None:
    """读取当前登录账号在当前租户中的本人员工只读资料（本人手机号原文，不写审计，过滤已过期角色分配）。"""
    effective_now = utc_now() if now is None else now
    emp_row = (
        await tenant_session.execute(
            select(Employee, Department)
            .outerjoin(Department, Department.id == Employee.primary_department_id)
            .where(
                Employee.account_id == account_id,
                Employee.employee_type == EmployeeType.MEMBER.value,
            )
        )
    ).one_or_none()
    if emp_row is None:
        return None

    employee, primary_dept = emp_row
    part_time_rows = (
        await tenant_session.execute(
            select(Department.id, Department.name)
            .join(EmployeeDepartment, EmployeeDepartment.department_id == Department.id)
            .where(EmployeeDepartment.employee_id == employee.id)
            .order_by(Department.sort_order.asc(), Department.name.asc(), Department.id.asc())
        )
    ).all()

    assignment_rows = (
        await tenant_session.execute(
            select(
                Role.id,
                Role.name,
                Department.id,
                Department.name,
            )
            .join(EmployeeRoleAssignment, EmployeeRoleAssignment.role_id == Role.id)
            .join(Department, Department.id == EmployeeRoleAssignment.department_id)
            .where(
                EmployeeRoleAssignment.employee_id == employee.id,
                or_(
                    EmployeeRoleAssignment.expires_at.is_(None),
                    EmployeeRoleAssignment.expires_at > effective_now,
                ),
            )
            .order_by(Role.name.asc(), Department.name.asc(), Role.id.asc(), Department.id.asc())
        )
    ).all()

    return MyEmployeeProfileSnapshot(
        employee_no=employee.employee_no or "",
        display_name=employee.display_name,
        primary_department=(
            MyEmployeeDepartmentSnapshot(department_id=primary_dept.id, name=primary_dept.name)
            if primary_dept is not None
            else None
        ),
        part_time_departments=[
            MyEmployeeDepartmentSnapshot(department_id=dept_id, name=dept_name) for dept_id, dept_name in part_time_rows
        ],
        position=employee.position,
        phone=employee.phone,
        role_assignments=[
            MyEmployeeRoleAssignmentSnapshot(
                role_id=role_id,
                role_name=role_name,
                department_id=dept_id,
                department_name=dept_name,
            )
            for role_id, role_name, dept_id, dept_name in assignment_rows
        ],
    )


__all__ = [
    "EMPLOYEE_EXPORT_DATA_SOURCE",
    "EMPLOYEE_EXPORT_SOURCE_KEY",
    "EmployeeExportDataSource",
    "EmployeePlatformFilterHits",
    "EmployeeRowData",
    "EmployeeRowEnrichment",
    "MyEmployeeDepartmentSnapshot",
    "MyEmployeeProfileSnapshot",
    "MyEmployeeRoleAssignmentSnapshot",
    "build_employee_filter_clause",
    "create_employee",
    "create_employee_export",
    "disable_employee",
    "download_employee_export",
    "enable_employee",
    "fetch_employee_page",
    "get_employee",
    "get_employee_export",
    "get_my_employee_profile",
    "list_employee_filter_options",
    "list_employees",
    "preview_employee_transfer",
    "project_employee_row",
    "transfer_employee",
    "update_employee",
]
