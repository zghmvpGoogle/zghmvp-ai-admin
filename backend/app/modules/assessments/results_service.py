"""月度考核结果查询与筛选选项服务（v2 #214）。

不直接注册为 AI 工具：
- 本模块提供面向结果列表页与后端导出服务共用的分页查询与联动选项服务；
- 面向管理者的自然语言结果筛选（list_filter）、单条结果摘要（record_summary）与只读 AI 工具（考核结果摘要、指标解释）
  将在工单 #218 中按已签定外发白名单（匿名化员工标识，绝不外发工号/姓名/手机号）独立注册。
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, Final
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy import ColumnElement, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.authorization import (
    TenantContext,
    align_read_grants_to_snapshot,
    apply_field_policy,
    field_level,
    scope_filter,
    scope_filter_all,
)
from app.auth.field_policy import FIELD_EMPLOYEE_PHONE, FieldPolicyLevel
from app.auth.guard import UtcClock, read_clock, utc_now
from app.auth.permissions import ASSESSMENT_RESULT_READ
from app.auth.tenant_admins import TENANT_ADMIN_GUARD_LOCK_TIMEOUT
from app.auth.tenant_audit import (
    TenantAuditAction,
    TenantAuditActorType,
    TenantAuditOutcome,
    write_tenant_audit,
)
from app.core.errors import AppError, ErrorCode
from app.core.pagination import clamp_page_size
from app.db.tenant.assessments import (
    AssessmentFormulaVersion,
    AssessmentResult,
    AssessmentRunBatch,
    AssessmentRunBatchStatus,
    AssessmentScheme,
)
from app.db.tenant.employees import Employee
from app.modules.assessments.schemas import (
    AssessmentResultBatchOption,
    AssessmentResultBatchSummary,
    AssessmentResultDepartmentOption,
    AssessmentResultItem,
    AssessmentResultListResponse,
    AssessmentResultMetricSummary,
    AssessmentResultOptionsResponse,
    AssessmentResultSchemeOption,
    ListAssessmentResultsQuery,
)
from app.tenancy import open_tenant_session

_RESULT_SENSITIVE_FIELDS: Final[Mapping[str, str]] = {"employee_phone": FIELD_EMPLOYEE_PHONE}


def _escape_like_pattern(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _parse_metric_summaries(raw: object) -> list[AssessmentResultMetricSummary]:
    if not isinstance(raw, list):
        return []
    summaries: list[AssessmentResultMetricSummary] = []
    for entry in raw:
        if not isinstance(entry, Mapping):
            continue
        code = entry.get("metric_code")
        name = entry.get("metric_name")
        final_score = entry.get("final_metric_score")
        weight = entry.get("weight")
        weighted = entry.get("weighted_score")
        if (
            isinstance(code, str)
            and isinstance(name, str)
            and isinstance(final_score, (int, float))
            and not isinstance(final_score, bool)
            and isinstance(weight, (int, float))
            and not isinstance(weight, bool)
            and isinstance(weighted, (int, float))
            and not isinstance(weighted, bool)
        ):
            summaries.append(
                AssessmentResultMetricSummary(
                    metric_code=code,
                    metric_name=name,
                    final_metric_score=float(final_score),
                    weight=float(weight),
                    weighted_score=float(weighted),
                )
            )
    return summaries


def _validate_score_range(min_score: float | None, max_score: float | None) -> None:
    if min_score is not None and not math.isfinite(min_score):
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "最低分必须是有效数字",
            detail={
                "fields": [
                    {
                        "loc": ["query", "min_score"],
                        "code": "invalid_number",
                        "message": "最低分必须是有效数字",
                    }
                ]
            },
        )
    if max_score is not None and not math.isfinite(max_score):
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "最高分必须是有效数字",
            detail={
                "fields": [
                    {
                        "loc": ["query", "max_score"],
                        "code": "invalid_number",
                        "message": "最高分必须是有效数字",
                    }
                ]
            },
        )
    if min_score is not None and max_score is not None and min_score > max_score:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "最低分不能大于最高分",
            detail={
                "fields": [
                    {
                        "loc": ["query", "min_score"],
                        "code": "invalid_score_range",
                        "message": "最低分不能大于最高分",
                    }
                ]
            },
        )


# 不注册为 AI 工具：供结果列表页与工单 #216 正式导出共用的统一筛选表达式构造器。
def build_assessment_result_filter_clause(
    ctx: TenantContext,
    query: ListAssessmentResultsQuery,
    *,
    permission_codes: Sequence[str] = (ASSESSMENT_RESULT_READ,),
) -> ColumnElement[bool]:
    """构造考核结果查询统一布尔过滤条件：强制叠加数据范围引擎（按固化主部门），关键字绝不匹配手机号。"""
    if not permission_codes:
        raise ValueError("permission_codes 不能为空")

    scope_expr = (
        scope_filter(
            ctx,
            permission_codes[0],
            domain_column=AssessmentResult.department_id,
            owner_column=AssessmentResult.employee_id,
        )
        if len(permission_codes) == 1
        else scope_filter_all(
            ctx,
            permission_codes,
            domain_column=AssessmentResult.department_id,
            owner_column=AssessmentResult.employee_id,
        )
    )

    clauses: list[ColumnElement[bool]] = [
        AssessmentRunBatch.status == AssessmentRunBatchStatus.SUCCEEDED.value,
        scope_expr,
    ]

    if query.batch_id is not None:
        clauses.append(AssessmentResult.batch_id == query.batch_id)
    else:
        clauses.append(AssessmentRunBatch.is_current.is_(True))

    if query.scheme_id is not None:
        clauses.append(AssessmentResult.scheme_id == query.scheme_id)
    if query.assessment_month is not None:
        clauses.append(AssessmentResult.assessment_month == query.assessment_month)
    if query.department_id is not None:
        clauses.append(AssessmentResult.department_id == query.department_id)

    if query.keyword is not None:
        clean_kw = query.keyword.strip()
        if clean_kw:
            pattern = f"%{_escape_like_pattern(clean_kw)}%"
            clauses.append(
                or_(
                    AssessmentResult.employee_name.ilike(pattern, escape="\\"),
                    AssessmentResult.employee_no.ilike(pattern, escape="\\"),
                )
            )

    if query.min_score is not None:
        clauses.append(AssessmentResult.total_score >= Decimal(str(query.min_score)))
    if query.max_score is not None:
        clauses.append(AssessmentResult.total_score <= Decimal(str(query.max_score)))

    return sa.and_(*clauses)


# 不注册为 AI 工具：供结果列表与工单 #216 正式导出共用的逐行显式白名单投影与字段策略处理器。
def project_assessment_result_row(
    ctx: TenantContext,
    result: AssessmentResult,
    *,
    is_current_batch: bool,
    scheme_code: str,
    scheme_name: str,
    formula_effective_month: str,
    formula_version_no: int,
    raw_phone: str | None,
) -> AssessmentResultItem:
    """按结果固化主部门域逐行应用统一字段策略，显式白名单构造结果列表条目。"""
    domain_id = result.department_id
    owner_id = result.employee_id

    phone_level = field_level(
        ctx,
        FIELD_EMPLOYEE_PHONE,
        domain_id=domain_id,
        owner_employee_id=owner_id,
    )
    policy_out = apply_field_policy(
        ctx,
        {"employee_phone": raw_phone},
        _RESULT_SENSITIVE_FIELDS,
        domain_id=domain_id,
        owner_employee_id=owner_id,
    )
    projected_phone = policy_out["employee_phone"]
    if projected_phone is not None and not isinstance(projected_phone, str):
        raise TypeError(f"手机号字段策略输出类型非法：{type(projected_phone).__name__}")

    summaries = _parse_metric_summaries(result.metric_details)
    return AssessmentResultItem(
        id=result.id,
        batch_id=result.batch_id,
        is_current_batch=is_current_batch,
        scheme_id=result.scheme_id,
        scheme_code=scheme_code,
        scheme_name=scheme_name,
        assessment_month=result.assessment_month,
        formula_version_id=result.formula_version_id,
        formula_effective_month=formula_effective_month,
        formula_version_no=formula_version_no,
        employee_id=owner_id,
        employee_no=result.employee_no,
        employee_name=result.employee_name,
        employee_phone=projected_phone,
        employee_phone_level=phone_level,
        department_id=domain_id,
        department_name=result.department_name,
        total_score=float(result.total_score),
        rank=int(result.rank),
        department_rank=int(result.department_rank),
        metric_count=len(summaries),
        metric_summaries=summaries,
        calculated_at=result.created_at,
    )


def _resolve_order_by(query: ListAssessmentResultsQuery) -> tuple[ColumnElement[Any], ...]:
    is_desc = query.sort_order == "desc"
    if query.sort_by == "total_score":
        primary = AssessmentResult.total_score.desc() if is_desc else AssessmentResult.total_score.asc()
        return (primary, AssessmentResult.employee_no.asc(), AssessmentResult.id.asc())
    if query.sort_by == "employee_no":
        primary = AssessmentResult.employee_no.desc() if is_desc else AssessmentResult.employee_no.asc()
        return (primary, AssessmentResult.id.asc())
    if query.sort_by == "employee_name":
        primary = AssessmentResult.employee_name.desc() if is_desc else AssessmentResult.employee_name.asc()
        return (primary, AssessmentResult.employee_no.asc(), AssessmentResult.id.asc())
    primary = AssessmentResult.rank.desc() if is_desc else AssessmentResult.rank.asc()
    return (primary, AssessmentResult.employee_no.asc(), AssessmentResult.id.asc())


async def _resolve_active_batch_summary(
    tenant_session: AsyncSession,
    *,
    ctx: TenantContext,
    query: ListAssessmentResultsQuery,
) -> AssessmentResultBatchSummary | None:
    """在调用人数据范围内解析当前查询锁定的单一批次摘要（域外无可见结果时返回 None 防存在性泄露）。"""
    scope_expr = scope_filter(
        ctx,
        ASSESSMENT_RESULT_READ,
        domain_column=AssessmentResult.department_id,
        owner_column=AssessmentResult.employee_id,
    )
    visible_batch_exists = sa.exists(
        select(sa.literal(1)).where(
            AssessmentResult.batch_id == AssessmentRunBatch.id,
            scope_expr,
        )
    )

    stmt = (
        select(
            AssessmentRunBatch,
            AssessmentScheme.code,
            AssessmentScheme.name,
            AssessmentFormulaVersion.effective_month,
            AssessmentFormulaVersion.version_no,
        )
        .join(AssessmentScheme, AssessmentScheme.id == AssessmentRunBatch.scheme_id)
        .join(AssessmentFormulaVersion, AssessmentFormulaVersion.id == AssessmentRunBatch.formula_version_id)
        .where(
            AssessmentRunBatch.status == AssessmentRunBatchStatus.SUCCEEDED.value,
            visible_batch_exists,
        )
    )
    if query.batch_id is not None:
        stmt = stmt.where(AssessmentRunBatch.id == query.batch_id)
        if query.scheme_id is not None:
            stmt = stmt.where(AssessmentRunBatch.scheme_id == query.scheme_id)
        if query.assessment_month is not None:
            stmt = stmt.where(AssessmentRunBatch.assessment_month == query.assessment_month)
    else:
        stmt = stmt.where(AssessmentRunBatch.is_current.is_(True))
        if query.scheme_id is not None:
            stmt = stmt.where(AssessmentRunBatch.scheme_id == query.scheme_id)
        if query.assessment_month is not None:
            stmt = stmt.where(AssessmentRunBatch.assessment_month == query.assessment_month)

    matched = (await tenant_session.execute(stmt.limit(2))).all()
    if len(matched) != 1:
        return None
    batch, scheme_code, scheme_name, formula_eff, formula_ver_no = matched[0]
    return AssessmentResultBatchSummary(
        id=batch.id,
        scheme_id=batch.scheme_id,
        scheme_code=str(scheme_code),
        scheme_name=str(scheme_name),
        assessment_month=batch.assessment_month,
        formula_version_id=batch.formula_version_id,
        formula_effective_month=str(formula_eff),
        formula_version_no=int(formula_ver_no),
        is_current=bool(batch.is_current),
        completed_at=batch.completed_at,
        created_at=batch.created_at,
    )


async def _commit_sensitive_viewed_audit(
    ctx: TenantContext,
    platform_session: AsyncSession,
    *,
    plain_employee_ids: Sequence[UUID],
    clock: UtcClock,
) -> None:
    """在短生命周期 READ COMMITTED 读写租户会话中写入敏感手机号明文查看数据访问审计。"""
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
            target_id=None,
            detail={
                "view": "list",
                "plain_row_count": len(plain_employee_ids),
                "employee_ids": ",".join(str(eid) for eid in plain_employee_ids),
            },
            proxy=ctx.to_audit_proxy(),
        )


# 不注册为 AI 工具：结果分页接口供前端表格与后端导出复用；只读 AI 工具与 list_filter 将在 #218 独立注册并匿名化外发。
async def list_assessment_results(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    query: ListAssessmentResultsQuery,
    *,
    clock: UtcClock = utc_now,
) -> AssessmentResultListResponse:
    """服务端分页查询月度考核结果（默认当前生效批次，可指定历史批次），经数据范围与字段策略过滤。"""
    _validate_score_range(query.min_score, query.max_score)
    aligned_ctx = await align_read_grants_to_snapshot(ctx, tenant_session, platform_session=platform_session)
    page_size = clamp_page_size(query.page_size)

    filter_clause = build_assessment_result_filter_clause(aligned_ctx, query)
    base_stmt = (
        select(
            AssessmentResult,
            AssessmentRunBatch.is_current,
            AssessmentScheme.code,
            AssessmentScheme.name,
            AssessmentFormulaVersion.effective_month,
            AssessmentFormulaVersion.version_no,
            Employee.phone,
        )
        .join(AssessmentRunBatch, AssessmentRunBatch.id == AssessmentResult.batch_id)
        .join(AssessmentScheme, AssessmentScheme.id == AssessmentResult.scheme_id)
        .join(AssessmentFormulaVersion, AssessmentFormulaVersion.id == AssessmentResult.formula_version_id)
        .outerjoin(Employee, Employee.id == AssessmentResult.employee_id)
        .where(filter_clause)
    )

    total = int((await tenant_session.execute(select(func.count()).select_from(base_stmt.subquery()))).scalar_one())
    order_cols = _resolve_order_by(query)
    rows = (
        await tenant_session.execute(
            base_stmt.order_by(*order_cols).limit(page_size).offset((query.page - 1) * page_size)
        )
    ).all()

    active_batch = await _resolve_active_batch_summary(tenant_session, ctx=aligned_ctx, query=query)

    items = [
        project_assessment_result_row(
            aligned_ctx,
            res,
            is_current_batch=bool(is_current_batch),
            scheme_code=str(scheme_code),
            scheme_name=str(scheme_name),
            formula_effective_month=str(formula_eff),
            formula_version_no=int(formula_ver_no),
            raw_phone=str(raw_phone) if raw_phone is not None else None,
        )
        for res, is_current_batch, scheme_code, scheme_name, formula_eff, formula_ver_no, raw_phone in rows
    ]

    plain_ids = [
        item.employee_id
        for item in items
        if item.employee_phone_level is FieldPolicyLevel.PLAIN and item.employee_phone is not None
    ]
    if plain_ids:
        await tenant_session.rollback()
        await _commit_sensitive_viewed_audit(
            aligned_ctx,
            platform_session,
            plain_employee_ids=plain_ids,
            clock=clock,
        )

    return AssessmentResultListResponse(
        items=items,
        total=total,
        page=query.page,
        page_size=page_size,
        active_batch=active_batch,
    )


# 不注册为 AI 工具：筛选联动选项仅供前端结果查询页下拉控件使用，按数据范围严格过滤可见方案/月份/批次/固化部门。
async def list_assessment_result_options(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    scheme_id: UUID | None = None,
    assessment_month: str | None = None,
) -> AssessmentResultOptionsResponse:
    """查询当前调用人在数据范围内可见的考核结果联动选项（方案、月份、成功批次、固化部门）。"""
    aligned_ctx = await align_read_grants_to_snapshot(ctx, tenant_session, platform_session=platform_session)
    scope_expr = scope_filter(
        aligned_ctx,
        ASSESSMENT_RESULT_READ,
        domain_column=AssessmentResult.department_id,
        owner_column=AssessmentResult.employee_id,
    )

    # 1) 可见方案列表（在数据范围内至少有 1 条成功批次结果）
    scheme_rows = (
        await tenant_session.execute(
            select(AssessmentScheme.id, AssessmentScheme.code, AssessmentScheme.name)
            .join(AssessmentResult, AssessmentResult.scheme_id == AssessmentScheme.id)
            .join(AssessmentRunBatch, AssessmentRunBatch.id == AssessmentResult.batch_id)
            .where(
                AssessmentRunBatch.status == AssessmentRunBatchStatus.SUCCEEDED.value,
                scope_expr,
            )
            .distinct()
            .order_by(AssessmentScheme.name.asc(), AssessmentScheme.code.asc())
        )
    ).all()
    schemes = [AssessmentResultSchemeOption(id=sid, code=str(code), name=str(name)) for sid, code, name in scheme_rows]

    # 2) 可见月份列表（按 scheme_id 联动，降序）
    month_stmt = (
        select(AssessmentResult.assessment_month)
        .join(AssessmentRunBatch, AssessmentRunBatch.id == AssessmentResult.batch_id)
        .where(
            AssessmentRunBatch.status == AssessmentRunBatchStatus.SUCCEEDED.value,
            scope_expr,
        )
    )
    if scheme_id is not None:
        month_stmt = month_stmt.where(AssessmentResult.scheme_id == scheme_id)
    months = [
        str(m)
        for m in (
            await tenant_session.execute(month_stmt.distinct().order_by(AssessmentResult.assessment_month.desc()))
        )
        .scalars()
        .all()
    ]

    # 3) 可见成功批次清单（含当前生效批次与历史批次及数据范围内可见人数）
    batch_stmt = (
        select(
            AssessmentRunBatch.id,
            AssessmentRunBatch.scheme_id,
            AssessmentScheme.code,
            AssessmentScheme.name,
            AssessmentRunBatch.assessment_month,
            AssessmentRunBatch.formula_version_id,
            AssessmentFormulaVersion.effective_month,
            AssessmentFormulaVersion.version_no,
            AssessmentRunBatch.is_current,
            AssessmentRunBatch.completed_at,
            AssessmentRunBatch.created_at,
            func.count(AssessmentResult.id).label("visible_row_count"),
        )
        .join(AssessmentResult, AssessmentResult.batch_id == AssessmentRunBatch.id)
        .join(AssessmentScheme, AssessmentScheme.id == AssessmentRunBatch.scheme_id)
        .join(AssessmentFormulaVersion, AssessmentFormulaVersion.id == AssessmentRunBatch.formula_version_id)
        .where(
            AssessmentRunBatch.status == AssessmentRunBatchStatus.SUCCEEDED.value,
            scope_expr,
        )
        .group_by(
            AssessmentRunBatch.id,
            AssessmentScheme.code,
            AssessmentScheme.name,
            AssessmentFormulaVersion.effective_month,
            AssessmentFormulaVersion.version_no,
        )
    )
    if scheme_id is not None:
        batch_stmt = batch_stmt.where(AssessmentRunBatch.scheme_id == scheme_id)
    if assessment_month is not None:
        batch_stmt = batch_stmt.where(AssessmentRunBatch.assessment_month == assessment_month)

    batch_rows = (
        await tenant_session.execute(
            batch_stmt.order_by(
                AssessmentRunBatch.assessment_month.desc(),
                AssessmentRunBatch.is_current.desc(),
                AssessmentRunBatch.completed_at.desc().nullslast(),
                AssessmentRunBatch.created_at.desc(),
            )
        )
    ).all()
    batches = [
        AssessmentResultBatchOption(
            id=bid,
            scheme_id=sid,
            scheme_code=str(s_code),
            scheme_name=str(s_name),
            assessment_month=str(month),
            formula_version_id=fver_id,
            formula_effective_month=str(fver_eff),
            formula_version_no=int(fver_no),
            is_current=bool(is_cur),
            visible_row_count=int(vis_count),
            completed_at=completed_at,
            created_at=created_at,
        )
        for (
            bid,
            sid,
            s_code,
            s_name,
            month,
            fver_id,
            fver_eff,
            fver_no,
            is_cur,
            completed_at,
            created_at,
            vis_count,
        ) in batch_rows
    ]

    # 4) 可见固化部门选项（按 scheme_id / assessment_month 联动，使仅持 assessment:result:read 的管理者可筛选部门）
    dept_stmt = (
        select(AssessmentResult.department_id, AssessmentResult.department_name)
        .join(AssessmentRunBatch, AssessmentRunBatch.id == AssessmentResult.batch_id)
        .where(
            AssessmentRunBatch.status == AssessmentRunBatchStatus.SUCCEEDED.value,
            scope_expr,
        )
    )
    if scheme_id is not None:
        dept_stmt = dept_stmt.where(AssessmentResult.scheme_id == scheme_id)
    if assessment_month is not None:
        dept_stmt = dept_stmt.where(AssessmentResult.assessment_month == assessment_month)

    dept_rows = (
        await tenant_session.execute(
            dept_stmt.distinct().order_by(
                AssessmentResult.department_name.asc(),
                AssessmentResult.department_id.asc(),
            )
        )
    ).all()
    # 同一 department_id 若历史改名，保留去重后的最近展示名
    dept_map: dict[UUID, str] = {}
    for did, dname in dept_rows:
        if did not in dept_map:
            dept_map[did] = str(dname)
    departments = [
        AssessmentResultDepartmentOption(department_id=did, department_name=dname) for did, dname in dept_map.items()
    ]

    return AssessmentResultOptionsResponse(
        schemes=schemes,
        months=months,
        batches=batches,
        departments=departments,
    )


__all__ = [
    "build_assessment_result_filter_clause",
    "list_assessment_result_options",
    "list_assessment_results",
    "project_assessment_result_row",
]
