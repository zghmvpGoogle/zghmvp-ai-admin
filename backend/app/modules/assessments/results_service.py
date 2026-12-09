"""月度考核结果查询、筛选选项与得分下钻明细服务（v2 #214 / #215）。

不直接注册为 AI 工具：
- 本模块提供面向结果列表页、得分下钻弹窗与后端导出服务共用的分页查询、联动选项与逐指标下钻服务；
- 面向管理者的自然语言结果筛选（list_filter）、单条结果摘要（record_summary）与只读 AI 工具（考核结果摘要、指标解释）
  将在工单 #218 中复用本模块 `load_scoped_assessment_result_detail` / `explain_metric_calculation_steps` 接缝，
  并按已签定外发白名单（匿名化员工标识，绝不外发工号/姓名/手机号）独立注册。
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any, Final
from uuid import UUID

import sqlalchemy as sa
from fastapi.responses import Response
from pydantic import TypeAdapter
from sqlalchemy import ColumnElement, func, or_, select, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.authorization import (
    TenantContext,
    align_read_grants_to_snapshot,
    allowed_domains,
    apply_field_policy,
    authorize_record,
    field_level,
    has_permission_anywhere,
    scope_filter,
    scope_filter_all,
)
from app.auth.field_policy import FIELD_EMPLOYEE_PHONE, FieldPolicyLevel
from app.auth.guard import UtcClock, read_clock, utc_now
from app.auth.permissions import ASSESSMENT_RESULT_EXPORT, ASSESSMENT_RESULT_READ
from app.auth.tenant_admins import TENANT_ADMIN_GUARD_LOCK_TIMEOUT
from app.auth.tenant_audit import (
    SensitiveViewedSource,
    TenantAuditAction,
    TenantAuditActorType,
    TenantAuditOutcome,
    write_tenant_audit,
)
from app.core.errors import AppError, ErrorCode
from app.core.pagination import clamp_page_size
from app.core.settings import FileDeliveryMode
from app.db.tenant.assessments import (
    AssessmentFormulaVersion,
    AssessmentFormulaVersionStatus,
    AssessmentResult,
    AssessmentRunBatch,
    AssessmentRunBatchStatus,
    AssessmentScheme,
)
from app.db.tenant.employees import Employee, EmployeeType
from app.db.tenant.exports import ExportScope
from app.engine.formulas.models import (
    AchievementRateStep,
    AdjustmentStep,
    CapFloorStep,
    CustomOperatorStep,
    FormulaDefinition,
    MetricDefinition,
    OperatorStep,
    PiecewiseBand,
    PiecewiseScoreStep,
    RatioStep,
)
from app.modules.assessments.dashboard_service import (
    SCORE_BUCKET_SPECS,
    score_bucket_case_expr,
    shift_year_month,
)
from app.modules.assessments.schemas import (
    AssessmentEmployeeTrendPoint,
    AssessmentResultBatchOption,
    AssessmentResultBatchSummary,
    AssessmentResultCalculationStep,
    AssessmentResultDepartmentOption,
    AssessmentResultDetail,
    AssessmentResultFormulaVersionInfo,
    AssessmentResultInputSnapshotInfo,
    AssessmentResultItem,
    AssessmentResultListResponse,
    AssessmentResultMetricDetail,
    AssessmentResultMetricSummary,
    AssessmentResultOptionsResponse,
    AssessmentResultRawInputValue,
    AssessmentResultSchemeOption,
    CreateAssessmentResultExportRequest,
    ExportJobResponse,
    ListAssessmentResultsQuery,
)
from app.modules.exports import service as exports_service
from app.tenancy import open_tenant_session

_RESULT_SENSITIVE_FIELDS: Final[Mapping[str, str]] = {"employee_phone": FIELD_EMPLOYEE_PHONE}
_RESULT_NOT_FOUND_MSG: Final[str] = "考核结果不存在"
_OPERATOR_STEP_ADAPTER: Final[TypeAdapter[OperatorStep]] = TypeAdapter(OperatorStep)
_EMPLOYEE_TREND_MONTHS: Final[int] = 6
ASSESSMENT_RESULT_EXPORT_SOURCE_KEY: Final[str] = "assessments.results"
ASSESSMENT_RESULT_EXPORT_TASK_KIND: Final[str] = "assessments.export_results"
_ASSESSMENT_RESULT_EXPORT_COLUMNS: Final[tuple[exports_service.ExportColumnSpec, ...]] = (
    exports_service.ExportColumnSpec(key="rank", header="排名"),
    exports_service.ExportColumnSpec(key="department_rank", header="部门排名"),
    exports_service.ExportColumnSpec(key="employee_no", header="工号"),
    exports_service.ExportColumnSpec(key="employee_name", header="姓名"),
    exports_service.ExportColumnSpec(key="employee_phone", header="手机号"),
    exports_service.ExportColumnSpec(key="department_name", header="固化部门"),
    exports_service.ExportColumnSpec(key="scheme_name", header="考核方案"),
    exports_service.ExportColumnSpec(key="assessment_month", header="考核月份"),
    exports_service.ExportColumnSpec(key="batch_type", header="批次类型"),
    exports_service.ExportColumnSpec(key="formula_version", header="公式版本"),
    exports_service.ExportColumnSpec(key="total_score", header="综合总分"),
    exports_service.ExportColumnSpec(key="metric_summaries", header="分项指标得分"),
    exports_service.ExportColumnSpec(key="calculated_at", header="计算时间"),
)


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
    recent_trend: Sequence[AssessmentEmployeeTrendPoint] = (),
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
        recent_trend=list(recent_trend),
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
    view: SensitiveViewedSource = "list",
    target_id: UUID | None = None,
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
            target_id=target_id,
            detail={
                "view": view,
                "plain_row_count": len(plain_employee_ids),
                "employee_ids": ",".join(str(eid) for eid in plain_employee_ids),
            },
            proxy=ctx.to_audit_proxy(),
        )


async def _load_recent_employee_trends(
    tenant_session: AsyncSession,
    *,
    ctx: TenantContext,
    page_results: Sequence[AssessmentResult],
) -> dict[tuple[UUID, UUID, str], list[AssessmentEmployeeTrendPoint]]:
    """单次批量查询当前页员工在同一方案下的近 6 个月当前生效批次得分序列（逐月严格受调用人数据范围隔离）。"""
    if not page_results:
        return {}

    scheme_ids = tuple({res.scheme_id for res in page_results})
    employee_ids = tuple({res.employee_id for res in page_results})
    min_window_month = min(
        shift_year_month(res.assessment_month, -(_EMPLOYEE_TREND_MONTHS - 1)) for res in page_results
    )
    max_window_month = max(res.assessment_month for res in page_results)

    scope_expr = scope_filter(
        ctx,
        ASSESSMENT_RESULT_READ,
        domain_column=AssessmentResult.department_id,
        owner_column=AssessmentResult.employee_id,
    )
    trend_rows = (
        await tenant_session.execute(
            select(
                AssessmentResult.scheme_id,
                AssessmentResult.employee_id,
                AssessmentResult.assessment_month,
                AssessmentResult.total_score,
            )
            .join(AssessmentRunBatch, AssessmentRunBatch.id == AssessmentResult.batch_id)
            .where(
                AssessmentRunBatch.status == AssessmentRunBatchStatus.SUCCEEDED.value,
                AssessmentRunBatch.is_current.is_(True),
                AssessmentResult.scheme_id.in_(scheme_ids),
                AssessmentResult.employee_id.in_(employee_ids),
                AssessmentResult.assessment_month >= min_window_month,
                AssessmentResult.assessment_month <= max_window_month,
                scope_expr,
            )
            .order_by(
                AssessmentResult.scheme_id.asc(),
                AssessmentResult.employee_id.asc(),
                AssessmentResult.assessment_month.asc(),
            )
        )
    ).all()

    grouped_series: dict[tuple[UUID, UUID], list[AssessmentEmployeeTrendPoint]] = {}
    for sid, eid, month, score in trend_rows:
        grouped_series.setdefault((sid, eid), []).append(
            AssessmentEmployeeTrendPoint(
                assessment_month=str(month),
                total_score=round(float(score), 2),
            )
        )

    result_map: dict[tuple[UUID, UUID, str], list[AssessmentEmployeeTrendPoint]] = {}
    for res in page_results:
        key = (res.scheme_id, res.employee_id, res.assessment_month)
        if key in result_map:
            continue
        start_month = shift_year_month(res.assessment_month, -(_EMPLOYEE_TREND_MONTHS - 1))
        series = grouped_series.get((res.scheme_id, res.employee_id), ())
        result_map[key] = [pt for pt in series if start_month <= pt.assessment_month <= res.assessment_month]
    return result_map


def _build_assessment_result_base_stmt(
    filter_clause: ColumnElement[bool],
) -> sa.Select[AssessmentResult, bool, str, str, str, int, str | None]:
    return (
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
    base_stmt = _build_assessment_result_base_stmt(filter_clause)

    total = int((await tenant_session.execute(select(func.count()).select_from(base_stmt.subquery()))).scalar_one())
    order_cols = _resolve_order_by(query)
    rows = (
        await tenant_session.execute(
            base_stmt.order_by(*order_cols).limit(page_size).offset((query.page - 1) * page_size)
        )
    ).all()

    active_batch = await _resolve_active_batch_summary(tenant_session, ctx=aligned_ctx, query=query)
    trend_map = await _load_recent_employee_trends(
        tenant_session,
        ctx=aligned_ctx,
        page_results=[row[0] for row in rows],
    )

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
            recent_trend=trend_map.get((res.scheme_id, res.employee_id, res.assessment_month), ()),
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


# ===========================================================================
# 得分下钻：逐指标计算步骤中文说明与单条结果明细（#215；供 #218 AI 复用）
# ===========================================================================


def _round_half_up(value: float, scale: int) -> float:
    if not math.isfinite(value):
        return value
    quant = Decimal("1") if scale <= 0 else Decimal(f"1e-{scale}")
    return float(Decimal(str(value)).quantize(quant, rounding=ROUND_HALF_UP))


def _fmt_num(value: float | int, *, max_decimals: int = 2) -> str:
    if isinstance(value, bool):
        return str(value)
    rounded = _round_half_up(float(value), max_decimals)
    if rounded == 0.0:
        rounded = 0.0
    if rounded.is_integer():
        return f"{int(rounded):,}"
    return f"{rounded:,.{max_decimals}f}".rstrip("0").rstrip(".")


def _fmt_pct(value: float) -> str:
    pct = _round_half_up(value * 100.0, 2)
    if pct == 0.0:
        pct = 0.0
    if pct.is_integer():
        return f"{int(pct)}%"
    return f"{pct:.2f}".rstrip("0").rstrip(".") + "%"


def _fmt_signed(value: float) -> str:
    prefix = "+" if value >= 0 else "-"
    return f"{prefix}{_fmt_num(abs(value), max_decimals=2)}"


def _to_numeric(raw: object) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val if math.isfinite(val) else None
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return None
        try:
            val = float(stripped)
        except ValueError:
            return None
        return val if math.isfinite(val) else None
    return None


def _matches_band(value: float, band: PiecewiseBand) -> bool:
    if band.min_value is not None:
        if band.include_min:
            if value < band.min_value:
                return False
        elif value <= band.min_value:
            return False
    if band.max_value is not None:
        if band.include_max:
            if value > band.max_value:
                return False
        elif value >= band.max_value:
            return False
    return True


def _format_band_interval(band: PiecewiseBand) -> str:
    if band.min_value is None and band.max_value is None:
        return "任意区间"
    if band.min_value is not None and band.max_value is None:
        op = "≥" if band.include_min else ">"
        return f"{op} {_fmt_num(band.min_value, max_decimals=4)}"
    if band.min_value is None and band.max_value is not None:
        op = "≤" if band.include_max else "<"
        return f"{op} {_fmt_num(band.max_value, max_decimals=4)}"
    assert band.min_value is not None
    assert band.max_value is not None
    left = "[" if band.include_min else "("
    right = "]" if band.include_max else ")"
    return f"{left}{_fmt_num(band.min_value, max_decimals=4)}, {_fmt_num(band.max_value, max_decimals=4)}{right}"


def _format_cap_floor_bounds(min_score: float | None, max_score: float | None) -> str:
    parts: list[str] = []
    if min_score is not None:
        parts.append(f"保底 {_fmt_num(min_score, max_decimals=2)} 分")
    if max_score is not None:
        parts.append(f"封顶 {_fmt_num(max_score, max_decimals=2)} 分")
    return "、".join(parts) if parts else "不限上下界"


# 不注册为 AI 工具：纯函数单指标中文步骤解释器；工单 #218 的只读 AI 工具 indicator_explain 将直接复用本函数。
def explain_metric_calculation_steps(
    *,
    steps: Sequence[OperatorStep],
    raw_values: Mapping[str, float | int | str | None],
    input_labels: Mapping[str, str],
    final_metric_score: float,
    precision_scale: int = 2,
) -> list[AssessmentResultCalculationStep]:
    """按考核算子顺序将单条指标的计算过程翻译为包含实际中间值的简体中文步骤说明。"""
    explained: list[AssessmentResultCalculationStep] = []
    current_val: float | None = None
    rate_scale = min(6, max(precision_scale + 2, 4))

    for idx, step in enumerate(steps, start=1):
        prev_val = current_val
        if isinstance(step, RatioStep):
            num_label = input_labels.get(step.numerator_column, step.numerator_column)
            den_label = input_labels.get(step.denominator_column, step.denominator_column)
            num_val = _to_numeric(raw_values.get(step.numerator_column))
            den_val = _to_numeric(raw_values.get(step.denominator_column))
            if den_val is None or den_val == 0.0 or num_val is None:
                out_val = float(step.zero_denominator_fallback)
                reason = (
                    f"分子「{num_label}」为空"
                    if num_val is None and den_val is not None and den_val != 0.0
                    else f"分母「{den_label}」为 0 或空值"
                )
                desc = (
                    f"计算占比（{num_label} ÷ {den_label}）：{reason}，"
                    f"按回退规则取值 {_fmt_num(out_val, max_decimals=rate_scale)}（{_fmt_pct(out_val)}）"
                )
            else:
                out_val = num_val / den_val
                desc = (
                    f"计算占比：{num_label}（{_fmt_num(num_val, max_decimals=4)}）÷ "
                    f"{den_label}（{_fmt_num(den_val, max_decimals=4)}）= "
                    f"{_fmt_num(out_val, max_decimals=rate_scale)}（{_fmt_pct(out_val)}）"
                )
            current_val = out_val
            explained.append(
                AssessmentResultCalculationStep(
                    step_no=idx,
                    op=step.op,
                    op_label="占比计算",
                    description=desc,
                    input_value=None,
                    output_value=_round_half_up(out_val, rate_scale),
                )
            )
            continue

        if isinstance(step, AchievementRateStep):
            act_label = input_labels.get(step.actual_column, step.actual_column)
            tgt_label = input_labels.get(step.target_column, step.target_column)
            act_val = _to_numeric(raw_values.get(step.actual_column))
            tgt_val = _to_numeric(raw_values.get(step.target_column))
            if step.direction == "higher_is_better":
                if tgt_val is None or tgt_val == 0.0 or act_val is None:
                    out_val = float(step.zero_target_fallback)
                    desc = (
                        f"正向指标达成率（{act_label} ÷ {tgt_label}）：目标值或实际值为 0 或空，"
                        f"按回退规则取达成率 {_fmt_num(out_val, max_decimals=rate_scale)}（{_fmt_pct(out_val)}）"
                    )
                else:
                    out_val = act_val / tgt_val
                    desc = (
                        f"正向指标达成率：{act_label}（{_fmt_num(act_val, max_decimals=4)}）÷ "
                        f"{tgt_label}（{_fmt_num(tgt_val, max_decimals=4)}）= "
                        f"{_fmt_num(out_val, max_decimals=rate_scale)}（{_fmt_pct(out_val)}）"
                    )
            else:
                if tgt_val is None or tgt_val == 0.0:
                    out_val = float(step.zero_target_fallback)
                    desc = (
                        f"逆向指标达成率（越低越好，{tgt_label} ÷ {act_label}）：目标上限为 0 或空，"
                        f"按回退规则取达成率 {_fmt_num(out_val, max_decimals=rate_scale)}（{_fmt_pct(out_val)}）"
                    )
                elif act_val is None or act_val == 0.0:
                    out_val = float(step.zero_actual_lower_is_better_fallback)
                    desc = (
                        f"逆向指标达成率（越低越好）：{act_label}为 0（零缺陷/最优），"
                        f"按回退规则取达成率 {_fmt_num(out_val, max_decimals=rate_scale)}（{_fmt_pct(out_val)}）"
                    )
                else:
                    out_val = tgt_val / act_val
                    desc = (
                        f"逆向指标达成率（越低越好）：{tgt_label}（{_fmt_num(tgt_val, max_decimals=4)}）÷ "
                        f"{act_label}（{_fmt_num(act_val, max_decimals=4)}）= "
                        f"{_fmt_num(out_val, max_decimals=rate_scale)}（{_fmt_pct(out_val)}）"
                    )
            current_val = out_val
            explained.append(
                AssessmentResultCalculationStep(
                    step_no=idx,
                    op=step.op,
                    op_label="达成率计算",
                    description=desc,
                    input_value=None,
                    output_value=_round_half_up(out_val, rate_scale),
                )
            )
            continue

        if isinstance(step, PiecewiseScoreStep):
            op_label = "分段线性插值" if step.mode == "linear" else "分段阶梯打分"
            if prev_val is None:
                default_text = _fmt_num(step.default_score, max_decimals=precision_scale)
                explained.append(
                    AssessmentResultCalculationStep(
                        step_no=idx,
                        op=step.op,
                        op_label=op_label,
                        description=f"按{op_label}规则映射得分（默认兜底 {default_text} 分）",
                        input_value=None,
                        output_value=None,
                    )
                )
                continue

            matched_band: PiecewiseBand | None = None
            for band in step.bands:
                if _matches_band(prev_val, band):
                    matched_band = band
                    break

            if matched_band is None:
                out_val = float(step.default_score)
                desc = (
                    f"输入值 {_fmt_num(prev_val, max_decimals=rate_scale)} 未命中任何分段区间，"
                    f"按兜底规则得 {_fmt_num(out_val, max_decimals=precision_scale)} 分"
                )
            elif (
                step.mode == "linear"
                and matched_band.end_score is not None
                and matched_band.min_value is not None
                and matched_band.max_value is not None
                and matched_band.max_value != matched_band.min_value
            ):
                ratio_in_band = (prev_val - matched_band.min_value) / (matched_band.max_value - matched_band.min_value)
                out_val = matched_band.score + ratio_in_band * (matched_band.end_score - matched_band.score)
                interval_str = _format_band_interval(matched_band)
                desc = (
                    f"命中分段区间 {interval_str}（线性插值 "
                    f"{_fmt_num(matched_band.score, max_decimals=precision_scale)}–"
                    f"{_fmt_num(matched_band.end_score, max_decimals=precision_scale)} 分），"
                    f"输入值 {_fmt_num(prev_val, max_decimals=rate_scale)} 插值计算得 "
                    f"{_fmt_num(out_val, max_decimals=precision_scale)} 分"
                )
            else:
                out_val = float(matched_band.score)
                interval_str = _format_band_interval(matched_band)
                desc = (
                    f"命中分段区间 {interval_str}（阶梯固定得分），"
                    f"输入值 {_fmt_num(prev_val, max_decimals=rate_scale)} 得 "
                    f"{_fmt_num(out_val, max_decimals=precision_scale)} 分"
                )

            current_val = out_val
            explained.append(
                AssessmentResultCalculationStep(
                    step_no=idx,
                    op=step.op,
                    op_label=op_label,
                    description=desc,
                    input_value=_round_half_up(prev_val, rate_scale),
                    output_value=_round_half_up(out_val, precision_scale),
                )
            )
            continue

        if isinstance(step, AdjustmentStep):
            col_label = input_labels.get(step.column, step.column)
            raw_delta = _to_numeric(raw_values.get(step.column))
            if raw_delta is None:
                delta_val = float(step.null_fill)
                null_note = f"（为空，按默认填充 {_fmt_num(delta_val, max_decimals=precision_scale)}）"
            else:
                delta_val = raw_delta
                null_note = ""

            if prev_val is None:
                action_word = "叠加" if step.operation == "add" else "扣减"
                delta_text = _fmt_num(delta_val, max_decimals=precision_scale)
                explained.append(
                    AssessmentResultCalculationStep(
                        step_no=idx,
                        op=step.op,
                        op_label="加减分调整",
                        description=f"{action_word}「{col_label}」{delta_text}{null_note}",
                        input_value=None,
                        output_value=None,
                    )
                )
                continue

            if step.operation == "add":
                out_val = prev_val + delta_val
                desc = (
                    f"在当前得分 {_fmt_num(prev_val, max_decimals=precision_scale)} 基础上叠加「{col_label}」"
                    f"（{_fmt_signed(delta_val)}{null_note}），调整后得 "
                    f"{_fmt_num(out_val, max_decimals=precision_scale)} 分"
                )
            else:
                out_val = prev_val - delta_val
                desc = (
                    f"在当前得分 {_fmt_num(prev_val, max_decimals=precision_scale)} 基础上扣减「{col_label}」"
                    f"（{_fmt_num(delta_val, max_decimals=precision_scale)}{null_note}），调整后得 "
                    f"{_fmt_num(out_val, max_decimals=precision_scale)} 分"
                )
            current_val = out_val
            explained.append(
                AssessmentResultCalculationStep(
                    step_no=idx,
                    op=step.op,
                    op_label="加减分调整",
                    description=desc,
                    input_value=_round_half_up(prev_val, precision_scale),
                    output_value=_round_half_up(out_val, precision_scale),
                )
            )
            continue

        if isinstance(step, CapFloorStep):
            bounds_text = _format_cap_floor_bounds(step.min_score, step.max_score)
            if prev_val is None:
                final_text = _fmt_num(final_metric_score, max_decimals=precision_scale)
                explained.append(
                    AssessmentResultCalculationStep(
                        step_no=idx,
                        op=step.op,
                        op_label="封顶保底裁剪",
                        description=f"应用封顶保底规则（{bounds_text}），最终得分 {final_text} 分",
                        input_value=None,
                        output_value=None,
                    )
                )
                continue

            clipped = prev_val
            triggered: str | None = None
            if step.min_score is not None and clipped < step.min_score:
                clipped = step.min_score
                triggered = "floor"
            if step.max_score is not None and clipped > step.max_score:
                clipped = step.max_score
                triggered = "cap"

            if triggered == "cap":
                desc = (
                    f"应用封顶保底规则（{bounds_text}）：当前得分 "
                    f"{_fmt_num(prev_val, max_decimals=precision_scale)} 超过上限，"
                    f"封顶裁剪为 {_fmt_num(clipped, max_decimals=precision_scale)} 分"
                )
            elif triggered == "floor":
                desc = (
                    f"应用封顶保底规则（{bounds_text}）：当前得分 "
                    f"{_fmt_num(prev_val, max_decimals=precision_scale)} 低于下限，"
                    f"保底调整为 {_fmt_num(clipped, max_decimals=precision_scale)} 分"
                )
            else:
                desc = (
                    f"应用封顶保底规则（{bounds_text}）：当前得分 "
                    f"{_fmt_num(prev_val, max_decimals=precision_scale)} 在允许范围内，"
                    f"保持 {_fmt_num(clipped, max_decimals=precision_scale)} 分不变"
                )
            current_val = clipped
            explained.append(
                AssessmentResultCalculationStep(
                    step_no=idx,
                    op=step.op,
                    op_label="封顶保底裁剪",
                    description=desc,
                    input_value=_round_half_up(prev_val, precision_scale),
                    output_value=_round_half_up(clipped, precision_scale),
                )
            )
            continue

        if isinstance(step, CustomOperatorStep):
            params_part = (
                "（参数：" + "，".join(f"{k}={v}" for k, v in step.params.items()) + "）" if step.params else ""
            )
            desc = (
                f"执行自定义算子「{step.operator_name}」{params_part}，"
                f"最终指标得分为 {_fmt_num(final_metric_score, max_decimals=precision_scale)} 分"
            )
            current_val = None
            explained.append(
                AssessmentResultCalculationStep(
                    step_no=idx,
                    op=step.op,
                    op_label="自定义算子",
                    description=desc,
                    input_value=_round_half_up(prev_val, precision_scale) if prev_val is not None else None,
                    output_value=None,
                )
            )
            continue

    return explained


def _parse_formula_definition(raw: object) -> FormulaDefinition | None:
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise ValueError(f"考核公式定义 JSONB 结构非法：期望对象，实际为 {type(raw).__name__}")
    return FormulaDefinition.model_validate(raw)


def _parse_operator_steps(
    raw_steps: object,
    fallback_metric_def: MetricDefinition | None,
) -> list[OperatorStep]:
    if raw_steps is None or (isinstance(raw_steps, list) and len(raw_steps) == 0):
        return list(fallback_metric_def.steps) if fallback_metric_def is not None else []
    if not isinstance(raw_steps, list):
        raise ValueError(f"指标计算步骤 JSONB 结构非法：期望数组，实际为 {type(raw_steps).__name__}")
    return [_OPERATOR_STEP_ADAPTER.validate_python(entry) for entry in raw_steps]


def _normalize_raw_values_map(raw: object) -> dict[str, float | int | str | None]:
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, float | int | str | None] = {}
    for k, v in raw.items():
        if not isinstance(k, str):
            continue
        if v is None or (isinstance(v, (int, float, str)) and not isinstance(v, bool)):
            out[k] = v
        else:
            out[k] = str(v)
    return out


def _build_metric_details(
    raw_metrics: object,
    formula_def: FormulaDefinition | None,
) -> list[AssessmentResultMetricDetail]:
    if not isinstance(raw_metrics, list):
        return []

    input_labels: dict[str, str] = (
        {inp.column_name: inp.label for inp in formula_def.inputs} if formula_def is not None else {}
    )
    metric_def_by_code: dict[str, MetricDefinition] = (
        {m.code: m for m in formula_def.metrics} if formula_def is not None else {}
    )
    default_scale = formula_def.precision_scale if formula_def is not None else 2

    details: list[AssessmentResultMetricDetail] = []
    for entry in raw_metrics:
        if not isinstance(entry, Mapping):
            continue
        code = entry.get("metric_code")
        name = entry.get("metric_name")
        unclamped = _to_numeric(entry.get("unclamped_score"))
        final_score = _to_numeric(entry.get("final_metric_score"))
        weight = _to_numeric(entry.get("weight"))
        weighted = _to_numeric(entry.get("weighted_score"))
        if (
            not isinstance(code, str)
            or not isinstance(name, str)
            or unclamped is None
            or final_score is None
            or weight is None
            or weighted is None
        ):
            continue

        metric_def = metric_def_by_code.get(code)
        raw_values = _normalize_raw_values_map(entry.get("raw_values"))

        # 按公式声明的输入列顺序组织带中文标签的原始输入清单，兼顾额外键值
        ordered_cols: list[str] = []
        if metric_def is not None:
            for col in metric_def.input_columns:
                if col in raw_values and col not in ordered_cols:
                    ordered_cols.append(col)
        for col in raw_values:
            if col not in ordered_cols:
                ordered_cols.append(col)

        raw_inputs = [
            AssessmentResultRawInputValue(
                column_name=col,
                label=input_labels.get(col, col),
                value=raw_values[col],
            )
            for col in ordered_cols
        ]

        ach_rate = _to_numeric(entry.get("achievement_rate"))
        raw_excerpt = entry.get("source_excerpt")
        source_excerpt = (
            raw_excerpt
            if isinstance(raw_excerpt, str) and raw_excerpt.strip()
            else (metric_def.source_excerpt if metric_def is not None else None)
        )
        steps = _parse_operator_steps(entry.get("steps"), metric_def)
        metric_scale = (
            metric_def.precision_scale
            if metric_def is not None and metric_def.precision_scale is not None
            else default_scale
        )
        calc_steps = explain_metric_calculation_steps(
            steps=steps,
            raw_values=raw_values,
            input_labels=input_labels,
            final_metric_score=final_score,
            precision_scale=metric_scale,
        )

        details.append(
            AssessmentResultMetricDetail(
                metric_code=code,
                metric_name=name,
                raw_values=raw_values,
                raw_inputs=raw_inputs,
                achievement_rate=ach_rate,
                unclamped_score=unclamped,
                final_metric_score=final_score,
                weight=weight,
                weighted_score=weighted,
                source_excerpt=source_excerpt,
                calculation_steps=calc_steps,
            )
        )
    return details


# 不注册为 AI 工具：单条考核结果范围校验与下钻装配内部接缝；
# 供本模块 API 与工单 #218（record_summary / indicator_explain）复用。
async def load_scoped_assessment_result_detail(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    *,
    result_id: UUID,
    platform_session: AsyncSession | None = None,
    include_sensitive_fields: bool = True,
) -> AssessmentResultDetail:
    """在统一数据范围引擎约束下加载单条月度考核结果完整下钻明细（不存在、跨租户或范围外一律返回 404）。"""
    aligned_ctx = await align_read_grants_to_snapshot(ctx, tenant_session, platform_session=platform_session)
    scope_expr = scope_filter(
        aligned_ctx,
        ASSESSMENT_RESULT_READ,
        domain_column=AssessmentResult.department_id,
        owner_column=AssessmentResult.employee_id,
    )

    row = (
        await tenant_session.execute(
            select(
                AssessmentResult,
                AssessmentRunBatch,
                AssessmentScheme.code,
                AssessmentScheme.name,
                AssessmentFormulaVersion,
                Employee.phone,
            )
            .join(AssessmentRunBatch, AssessmentRunBatch.id == AssessmentResult.batch_id)
            .join(AssessmentScheme, AssessmentScheme.id == AssessmentResult.scheme_id)
            .join(AssessmentFormulaVersion, AssessmentFormulaVersion.id == AssessmentResult.formula_version_id)
            .outerjoin(Employee, Employee.id == AssessmentResult.employee_id)
            .where(
                AssessmentResult.id == result_id,
                AssessmentRunBatch.status == AssessmentRunBatchStatus.SUCCEEDED.value,
                scope_expr,
            )
        )
    ).one_or_none()

    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, _RESULT_NOT_FOUND_MSG)

    result, batch, scheme_code, scheme_name, formula_ver, raw_phone = row

    if include_sensitive_fields:
        phone_level = field_level(
            aligned_ctx,
            FIELD_EMPLOYEE_PHONE,
            domain_id=result.department_id,
            owner_employee_id=result.employee_id,
        )
        policy_out = apply_field_policy(
            aligned_ctx,
            {"employee_phone": str(raw_phone) if raw_phone is not None else None},
            _RESULT_SENSITIVE_FIELDS,
            domain_id=result.department_id,
            owner_employee_id=result.employee_id,
        )
        projected_phone = policy_out["employee_phone"]
        if projected_phone is not None and not isinstance(projected_phone, str):
            raise TypeError(f"手机号字段策略输出类型非法：{type(projected_phone).__name__}")
    else:
        phone_level = FieldPolicyLevel.HIDE
        projected_phone = None

    formula_def = _parse_formula_definition(formula_ver.formula_definition)
    metrics = _build_metric_details(result.metric_details, formula_def)

    formula_info = AssessmentResultFormulaVersionInfo(
        formula_version_id=formula_ver.id,
        version_no=int(formula_ver.version_no),
        effective_month=str(formula_ver.effective_month),
        published_at=formula_ver.published_at,
        formula_sha256=formula_ver.definition_hash,
        formula_name=formula_def.name if formula_def is not None else None,
        precision_scale=formula_def.precision_scale if formula_def is not None else 2,
        normalize_weights=formula_def.total_score.normalize_weights if formula_def is not None else False,
        min_total_score=formula_def.total_score.min_total_score if formula_def is not None else None,
        max_total_score=formula_def.total_score.max_total_score if formula_def is not None else None,
    )
    snapshot_info = AssessmentResultInputSnapshotInfo(
        input_snapshot_storage_key=batch.input_snapshot_storage_key,
        input_snapshot_sha256=batch.input_snapshot_sha256,
        input_row_count=batch.input_row_count,
    )

    return AssessmentResultDetail(
        id=result.id,
        batch_id=result.batch_id,
        is_current_batch=bool(batch.is_current),
        scheme_id=result.scheme_id,
        scheme_code=str(scheme_code),
        scheme_name=str(scheme_name),
        assessment_month=result.assessment_month,
        employee_id=result.employee_id,
        employee_no=result.employee_no,
        employee_name=result.employee_name,
        employee_phone=projected_phone,
        employee_phone_level=phone_level,
        department_id=result.department_id,
        department_name=result.department_name,
        total_score=float(result.total_score),
        rank=int(result.rank),
        department_rank=int(result.department_rank),
        calculated_at=result.created_at,
        batch_completed_at=batch.completed_at,
        formula_version=formula_info,
        input_snapshot=snapshot_info,
        metrics=metrics,
    )


# 不注册为 AI 工具：下钻接口直接向前端返回完整个人考核明细与策略后手机号；
# 工单 #218 将基于 load_scoped_assessment_result_detail 独立注册脱敏/匿名化后的 record_summary 与 indicator_explain。
async def get_assessment_result_detail(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    result_id: UUID,
    clock: UtcClock = utc_now,
) -> AssessmentResultDetail:
    """获取单条月度考核结果得分下钻明细，执行统一数据范围、字段策略与明文敏感查看审计。"""
    detail = await load_scoped_assessment_result_detail(
        ctx,
        tenant_session,
        result_id=result_id,
        platform_session=platform_session,
        include_sensitive_fields=True,
    )

    if detail.employee_phone_level is FieldPolicyLevel.PLAIN and detail.employee_phone is not None:
        await tenant_session.rollback()
        await _commit_sensitive_viewed_audit(
            ctx,
            platform_session,
            plain_employee_ids=[detail.employee_id],
            clock=clock,
            view="detail",
            target_id=detail.employee_id,
        )

    return detail


# ===========================================================================
# 考核结果正式导出（#216；复用导出底座与同源筛选/字段策略）
# ===========================================================================


def _assessment_result_item_to_export_row(item: AssessmentResultItem) -> exports_service.ExportRowRecord:
    phone_cell = "" if item.employee_phone_level is FieldPolicyLevel.HIDE else (item.employee_phone or "")
    batch_type_cell = "当前生效" if item.is_current_batch else "历史批次"
    formula_cell = f"v{item.formula_version_no}（{item.formula_effective_month}）"
    metrics_cell = "；".join(
        f"{m.metric_name}: {m.final_metric_score:.2f}（权重 {m.weight:g}，加权 {m.weighted_score:.2f}）"
        for m in item.metric_summaries
    )
    cells = (
        str(item.rank),
        str(item.department_rank),
        item.employee_no,
        item.employee_name,
        phone_cell,
        item.department_name,
        item.scheme_name,
        item.assessment_month,
        batch_type_cell,
        formula_cell,
        f"{item.total_score:.2f}",
        metrics_cell,
        exports_service.format_export_datetime(item.calculated_at),
    )
    return exports_service.ExportRowRecord(
        object_id=item.id,
        domain_id=item.department_id,
        cells=cells,
        field_levels={FIELD_EMPLOYEE_PHONE: item.employee_phone_level},
    )


class AssessmentResultExportDataSource:
    """月度考核结果正式导出数据源实现：100% 复用结果列表筛选、固化部门数据范围、排序与逐行字段策略（ADR 0004）。"""

    @property
    def source_key(self) -> str:
        return ASSESSMENT_RESULT_EXPORT_SOURCE_KEY

    @property
    def task_kind(self) -> str:
        return ASSESSMENT_RESULT_EXPORT_TASK_KIND

    @property
    def read_permission(self) -> str:
        return ASSESSMENT_RESULT_READ

    @property
    def export_permission(self) -> str:
        return ASSESSMENT_RESULT_EXPORT

    @property
    def default_file_stem(self) -> str:
        return "考核结果"

    @property
    def ascii_fallback_filename(self) -> str:
        return "assessment_results.xlsx"

    @property
    def columns(self) -> tuple[exports_service.ExportColumnSpec, ...]:
        return _ASSESSMENT_RESULT_EXPORT_COLUMNS

    @property
    def field_keys(self) -> tuple[str, ...]:
        return (FIELD_EMPLOYEE_PHONE,)

    def normalize_query(self, query: ListAssessmentResultsQuery) -> dict[str, object]:
        dumped: dict[str, object] = query.model_dump(mode="json")
        return dumped

    def parse_query(self, raw: Mapping[str, object]) -> ListAssessmentResultsQuery:
        return ListAssessmentResultsQuery.model_validate(dict(raw))

    async def has_any_export_domain(
        self,
        ctx: TenantContext,
        tenant_session: AsyncSession,
    ) -> bool:
        if ctx.is_support_session:
            return False
        if allowed_domains(ctx, ASSESSMENT_RESULT_READ) & allowed_domains(ctx, ASSESSMENT_RESULT_EXPORT):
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
            ASSESSMENT_RESULT_READ,
            domain_id=caller_primary_dept,
            owner_employee_id=ctx.employee_id,
        ) and authorize_record(
            ctx,
            ASSESSMENT_RESULT_EXPORT,
            domain_id=caller_primary_dept,
            owner_employee_id=ctx.employee_id,
        )

    async def count_eligible_rows(
        self,
        ctx: TenantContext,
        tenant_session: AsyncSession,
        platform_session: AsyncSession,
        query: ListAssessmentResultsQuery,
        *,
        scope: ExportScope,
    ) -> int:
        del platform_session
        _validate_score_range(query.min_score, query.max_score)
        if scope is ExportScope.CURRENT_PAGE:
            page_size = clamp_page_size(query.page_size)
            filter_clause = build_assessment_result_filter_clause(
                ctx,
                query,
                permission_codes=(ASSESSMENT_RESULT_READ,),
            )
            order_cols = _resolve_order_by(query)
            page_rows = (
                await tenant_session.execute(
                    select(AssessmentResult.department_id, AssessmentResult.employee_id)
                    .join(AssessmentRunBatch, AssessmentRunBatch.id == AssessmentResult.batch_id)
                    .where(filter_clause)
                    .order_by(*order_cols)
                    .limit(page_size)
                    .offset((query.page - 1) * page_size)
                )
            ).all()
            return sum(
                1
                for dept_id, emp_id in page_rows
                if authorize_record(
                    ctx,
                    ASSESSMENT_RESULT_EXPORT,
                    domain_id=dept_id,
                    owner_employee_id=emp_id,
                )
            )

        filter_clause = build_assessment_result_filter_clause(
            ctx,
            query,
            permission_codes=(ASSESSMENT_RESULT_READ, ASSESSMENT_RESULT_EXPORT),
        )
        count_val = (
            await tenant_session.execute(
                select(func.count(AssessmentResult.id))
                .join(AssessmentRunBatch, AssessmentRunBatch.id == AssessmentResult.batch_id)
                .where(filter_clause)
            )
        ).scalar_one()
        return int(count_val)

    async def fetch_eligible_rows_batch(
        self,
        ctx: TenantContext,
        tenant_session: AsyncSession,
        platform_session: AsyncSession,
        query: ListAssessmentResultsQuery,
        *,
        scope: ExportScope,
        batch_offset: int,
        batch_limit: int,
    ) -> list[exports_service.ExportRowRecord]:
        del platform_session
        _validate_score_range(query.min_score, query.max_score)
        order_cols = _resolve_order_by(query)

        if scope is ExportScope.CURRENT_PAGE:
            if batch_offset > 0:
                return []
            page_size = clamp_page_size(query.page_size)
            filter_clause = build_assessment_result_filter_clause(
                ctx,
                query,
                permission_codes=(ASSESSMENT_RESULT_READ,),
            )
            rows = (
                await tenant_session.execute(
                    _build_assessment_result_base_stmt(filter_clause)
                    .order_by(*order_cols)
                    .limit(page_size)
                    .offset((query.page - 1) * page_size)
                )
            ).all()
            records: list[exports_service.ExportRowRecord] = []
            for res, is_current_batch, scheme_code, scheme_name, formula_eff, formula_ver_no, raw_phone in rows:
                if not authorize_record(
                    ctx,
                    ASSESSMENT_RESULT_EXPORT,
                    domain_id=res.department_id,
                    owner_employee_id=res.employee_id,
                ):
                    continue
                item = project_assessment_result_row(
                    ctx,
                    res,
                    is_current_batch=bool(is_current_batch),
                    scheme_code=str(scheme_code),
                    scheme_name=str(scheme_name),
                    formula_effective_month=str(formula_eff),
                    formula_version_no=int(formula_ver_no),
                    raw_phone=str(raw_phone) if raw_phone is not None else None,
                )
                records.append(_assessment_result_item_to_export_row(item))
            return records

        filter_clause = build_assessment_result_filter_clause(
            ctx,
            query,
            permission_codes=(ASSESSMENT_RESULT_READ, ASSESSMENT_RESULT_EXPORT),
        )
        rows = (
            await tenant_session.execute(
                _build_assessment_result_base_stmt(filter_clause)
                .order_by(*order_cols)
                .offset(batch_offset)
                .limit(batch_limit)
            )
        ).all()
        return [
            _assessment_result_item_to_export_row(
                project_assessment_result_row(
                    ctx,
                    res,
                    is_current_batch=bool(is_current_batch),
                    scheme_code=str(scheme_code),
                    scheme_name=str(scheme_name),
                    formula_effective_month=str(formula_eff),
                    formula_version_no=int(formula_ver_no),
                    raw_phone=str(raw_phone) if raw_phone is not None else None,
                )
            )
            for res, is_current_batch, scheme_code, scheme_name, formula_eff, formula_ver_no, raw_phone in rows
        ]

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
                select(
                    AssessmentResult.id,
                    AssessmentResult.department_id,
                    AssessmentResult.employee_id,
                ).where(AssessmentResult.id == sa.any_(id_array))
            )
        ).all()
        return {
            res_id: exports_service.ExportObjectLiveState(
                object_id=res_id,
                domain_id=dept_id,
                owner_employee_id=emp_id,
            )
            for res_id, dept_id, emp_id in rows
        }


ASSESSMENT_RESULT_EXPORT_DATA_SOURCE: Final[AssessmentResultExportDataSource] = AssessmentResultExportDataSource()
exports_service.register_export_data_source(ASSESSMENT_RESULT_EXPORT_DATA_SOURCE)


# 不注册为 AI 工具：签定表禁止 AI 触发正式批量导出文件生成（ADR 0004）。
async def create_assessment_result_export(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    payload: CreateAssessmentResultExportRequest,
    storage_root: Path,
    clock: UtcClock = utc_now,
) -> tuple[int, ExportJobResponse]:
    """创建月度考核结果正式导出任务（委托 exports.service 统一执行资格分流、授权快照与水印生成）。"""
    return await exports_service.create_export(
        ctx,
        tenant_session,
        platform_session,
        source=ASSESSMENT_RESULT_EXPORT_DATA_SOURCE,
        scope=payload.scope,
        query=payload.query,
        storage_root=storage_root,
        clock=clock,
    )


# 不注册为 AI 工具：查询导出任务进度仅供发起人前端与任务中心轮询下载使用。
async def get_assessment_result_export(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    *,
    export_id: UUID,
) -> ExportJobResponse:
    """查询本人发起的考核结果导出任务状态。"""
    return await exports_service.get_export_job(
        ctx,
        tenant_session,
        source_key=ASSESSMENT_RESULT_EXPORT_SOURCE_KEY,
        export_id=export_id,
    )


# 不注册为 AI 工具：手动重试失败异步导出任务仅供发起人经任务中心或前端触发。
async def retry_assessment_result_export(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    export_id: UUID,
    clock: UtcClock = utc_now,
) -> ExportJobResponse:
    """手动重试失败且可重试的考核结果异步导出任务。"""
    return await exports_service.retry_export_job(
        ctx,
        tenant_session,
        platform_session,
        source_key=ASSESSMENT_RESULT_EXPORT_SOURCE_KEY,
        export_id=export_id,
        clock=clock,
    )


# 不注册为 AI 工具：下载正式导出文件须经逐行对称授权复核并由文件模块统一下载出口直出，严禁向 AI 开放。
async def download_assessment_result_export(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    export_id: UUID,
    storage_root: Path,
    delivery_mode: FileDeliveryMode = FileDeliveryMode.DIRECT,
    clock: UtcClock = utc_now,
) -> Response:
    """下载考核结果正式导出文件（逐行复核固化部门域的读权、导出权与敏感字段策略）。"""
    return await exports_service.download_export_file(
        ctx,
        tenant_session,
        platform_session,
        source=ASSESSMENT_RESULT_EXPORT_DATA_SOURCE,
        export_id=export_id,
        storage_root=storage_root,
        delivery_mode=delivery_mode,
        clock=clock,
    )


# ===========================================================================
# 只读 AI 工具业务服务：匿名化结果汇总与指标规则解释（#218）
# ===========================================================================

IDENTITY_INPUT_COLUMNS: Final[frozenset[str]] = frozenset(
    {
        "employee_no",
        "employee_name",
        "display_name",
        "employee_id",
        "account_id",
        "phone",
        "mobile",
        "employee_phone",
        "email",
        "id_card",
        "username",
        "login",
    }
)


@dataclass(frozen=True, slots=True)
class ScopedScoreBand:
    band_label: str
    count: int
    ratio: float


@dataclass(frozen=True, slots=True)
class ScopedDepartmentAverage:
    department_name: str
    participant_count: int
    average_score: float
    min_score: float
    max_score: float


@dataclass(frozen=True, slots=True)
class ScopedMetricAverage:
    metric_code: str
    metric_name: str
    average_score: float
    weight: float


@dataclass(frozen=True, slots=True)
class ScopedAnonymousSample:
    employee_label: str
    department_name: str
    total_score: float
    rank: int
    department_rank: int


@dataclass(frozen=True, slots=True)
class ScopedAssessmentResultsSummary:
    scheme_code: str
    scheme_name: str
    assessment_month: str
    department_filter: str | None
    formula_version_no: int
    formula_effective_month: str
    participant_count: int
    average_score: float
    median_score: float
    min_score: float
    max_score: float
    score_bands: tuple[ScopedScoreBand, ...]
    department_averages: tuple[ScopedDepartmentAverage, ...]
    metric_averages: tuple[ScopedMetricAverage, ...]
    top_samples: tuple[ScopedAnonymousSample, ...]
    bottom_samples: tuple[ScopedAnonymousSample, ...]


@dataclass(frozen=True, slots=True)
class ScopedIndicatorInputColumn:
    column_name: str
    label: str
    required: bool


@dataclass(frozen=True, slots=True)
class ScopedIndicatorStepExplanation:
    step_no: int
    op: str
    op_label: str
    description: str


@dataclass(frozen=True, slots=True)
class ScopedAssessmentIndicatorExplanation:
    scheme_code: str
    scheme_name: str
    formula_version_no: int
    formula_effective_month: str
    assessment_month: str | None
    metric_code: str
    metric_name: str
    weight: float
    precision_scale: int
    normalize_weights: bool
    input_columns: tuple[ScopedIndicatorInputColumn, ...]
    source_excerpt: str | None
    steps: tuple[ScopedIndicatorStepExplanation, ...]
    total_score_rule: str


def _parse_optional_uuid(raw: str) -> UUID | None:
    try:
        return UUID(raw)
    except ValueError:
        return None


def _match_scheme_candidate(
    raw_query: str,
    candidates: Sequence[tuple[UUID, str, str]],
) -> tuple[UUID, str, str] | None:
    """仅在当前调用人可见的方案候选中按编号、编码或名称匹配考核方案。"""
    key = raw_query.strip()
    if not key:
        return None
    parsed_uuid = _parse_optional_uuid(key)
    if parsed_uuid is not None:
        for item in candidates:
            if item[0] == parsed_uuid:
                return item
    lower_key = key.lower()
    for item in candidates:
        if item[1].lower() == lower_key or item[2].lower() == lower_key:
            return item
    fuzzy = [item for item in candidates if lower_key in item[2].lower() or lower_key in item[1].lower()]
    if len(fuzzy) == 1:
        return fuzzy[0]
    return None


# 不注册为 AI 工具：纯函数单指标规则定义中文解释器；供本模块 tools.py 的 assessment_indicator_explain 工具复用。
def explain_metric_definition_steps(
    *,
    steps: Sequence[OperatorStep],
    input_labels: Mapping[str, str],
    precision_scale: int = 2,
) -> list[ScopedIndicatorStepExplanation]:
    """将指标公式算子定义翻译为不依赖任何员工数据的简体中文规则说明。"""
    rate_scale = min(6, max(precision_scale + 2, 4))
    explained: list[ScopedIndicatorStepExplanation] = []

    for idx, step in enumerate(steps, start=1):
        if isinstance(step, RatioStep):
            num_label = input_labels.get(step.numerator_column, step.numerator_column)
            den_label = input_labels.get(step.denominator_column, step.denominator_column)
            fb = float(step.zero_denominator_fallback)
            desc = (
                f"计算「{num_label}」÷「{den_label}」的占比；"
                f"当分母为 0 或空值时回退取 {_fmt_num(fb, max_decimals=rate_scale)}（{_fmt_pct(fb)}）。"
            )
            explained.append(
                ScopedIndicatorStepExplanation(step_no=idx, op=step.op, op_label="占比计算", description=desc)
            )
            continue

        if isinstance(step, AchievementRateStep):
            act_label = input_labels.get(step.actual_column, step.actual_column)
            tgt_label = input_labels.get(step.target_column, step.target_column)
            zero_tgt_fb = float(step.zero_target_fallback)
            if step.direction == "higher_is_better":
                fb_txt = f"{_fmt_num(zero_tgt_fb, max_decimals=rate_scale)}（{_fmt_pct(zero_tgt_fb)}）"
                desc = (
                    f"计算正向达成率（越高越好）：「{act_label}」÷「{tgt_label}」；当目标值为 0 或空时回退取 {fb_txt}。"
                )
            else:
                zero_act_fb = float(step.zero_actual_lower_is_better_fallback)
                act_fb_txt = f"{_fmt_num(zero_act_fb, max_decimals=rate_scale)}（{_fmt_pct(zero_act_fb)}）"
                tgt_fb_txt = f"{_fmt_num(zero_tgt_fb, max_decimals=rate_scale)}（{_fmt_pct(zero_tgt_fb)}）"
                desc = (
                    f"计算逆向达成率（越低越好）：「{tgt_label}」÷「{act_label}」；"
                    f"当实际值为 0（最优/零缺陷）时取 {act_fb_txt}，"
                    f"当目标上限为 0 或空时回退取 {tgt_fb_txt}。"
                )
            explained.append(
                ScopedIndicatorStepExplanation(step_no=idx, op=step.op, op_label="达成率计算", description=desc)
            )
            continue

        if isinstance(step, PiecewiseScoreStep):
            op_label = "分段线性插值" if step.mode == "linear" else "分段阶梯打分"
            band_parts: list[str] = []
            for band in step.bands:
                interval = _format_band_interval(band)
                if step.mode == "linear" and band.end_score is not None:
                    score_txt = (
                        f"线性插值 {_fmt_num(band.score, max_decimals=precision_scale)}–"
                        f"{_fmt_num(band.end_score, max_decimals=precision_scale)} 分"
                    )
                else:
                    score_txt = f"得 {_fmt_num(band.score, max_decimals=precision_scale)} 分"
                band_parts.append(f"区间 {interval} {score_txt}")
            bands_summary = "；".join(band_parts) if band_parts else "无显式分段区间"
            desc = (
                f"按{op_label}规则将前步数值映射为得分：{bands_summary}；"
                f"未命中任何区间时兜底得 {_fmt_num(step.default_score, max_decimals=precision_scale)} 分。"
            )
            explained.append(
                ScopedIndicatorStepExplanation(step_no=idx, op=step.op, op_label=op_label, description=desc)
            )
            continue

        if isinstance(step, AdjustmentStep):
            col_label = input_labels.get(step.column, step.column)
            action = "叠加" if step.operation == "add" else "扣减"
            desc = (
                f"在当前得分基础上{action}「{col_label}」"
                f"（该字段为空时默认填充 {_fmt_num(step.null_fill, max_decimals=precision_scale)}）。"
            )
            explained.append(
                ScopedIndicatorStepExplanation(step_no=idx, op=step.op, op_label="加减分调整", description=desc)
            )
            continue

        if isinstance(step, CapFloorStep):
            bounds_text = _format_cap_floor_bounds(step.min_score, step.max_score)
            desc = f"对当前指标得分应用封顶保底裁剪（{bounds_text}）。"
            explained.append(
                ScopedIndicatorStepExplanation(step_no=idx, op=step.op, op_label="封顶保底裁剪", description=desc)
            )
            continue

        if isinstance(step, CustomOperatorStep):
            params_part = (
                "（参数：" + "，".join(f"{k}={v}" for k, v in step.params.items()) + "）" if step.params else ""
            )
            desc = f"执行已登记自定义算子「{step.operator_name}」{params_part}。"
            explained.append(
                ScopedIndicatorStepExplanation(step_no=idx, op=step.op, op_label="自定义算子", description=desc)
            )
            continue

    return explained


# 不注册为 AI 工具：只读 AI 工具 assessment_results_summary 的底层受限汇总服务（全过程经数据范围过滤且零 PII 输出）。
async def summarize_scoped_assessment_results(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    scheme: str | None = None,
    assessment_month: str | None = None,
    department: str | None = None,
    sample_limit: int = 5,
) -> ScopedAssessmentResultsSummary:
    """在当前用户数据范围内汇总当前生效批次考核结果，仅输出统计量与匿名化样例（员工 #1…）。"""
    aligned_ctx = await align_read_grants_to_snapshot(ctx, tenant_session, platform_session=platform_session)
    if not has_permission_anywhere(aligned_ctx, ASSESSMENT_RESULT_READ):
        raise AppError(ErrorCode.PERMISSION_DENIED, "无权查看考核结果")

    scope_expr = scope_filter(
        aligned_ctx,
        ASSESSMENT_RESULT_READ,
        domain_column=AssessmentResult.department_id,
        owner_column=AssessmentResult.employee_id,
    )

    # 1) 查询调用人数据范围内存在当前生效结果的方案清单
    visible_scheme_rows = (
        await tenant_session.execute(
            select(
                AssessmentScheme.id,
                AssessmentScheme.code,
                AssessmentScheme.name,
                func.max(AssessmentResult.assessment_month).label("latest_month"),
            )
            .join(AssessmentResult, AssessmentResult.scheme_id == AssessmentScheme.id)
            .join(AssessmentRunBatch, AssessmentRunBatch.id == AssessmentResult.batch_id)
            .where(
                AssessmentRunBatch.status == AssessmentRunBatchStatus.SUCCEEDED.value,
                AssessmentRunBatch.is_current.is_(True),
                scope_expr,
            )
            .group_by(AssessmentScheme.id, AssessmentScheme.code, AssessmentScheme.name)
            .order_by(func.max(AssessmentResult.assessment_month).desc(), AssessmentScheme.name.asc())
        )
    ).all()

    if not visible_scheme_rows:
        raise AppError(ErrorCode.NOT_FOUND, "当前数据范围内暂无可查看的考核结果")

    scheme_candidates = [(sid, str(scode), str(sname)) for sid, scode, sname, _m in visible_scheme_rows]
    if scheme is not None and scheme.strip():
        matched_scheme = _match_scheme_candidate(scheme, scheme_candidates)
        if matched_scheme is None:
            raise AppError(ErrorCode.NOT_FOUND, "考核方案不存在或当前无可见结果")
        target_scheme_id, target_scheme_code, target_scheme_name = matched_scheme
    else:
        target_scheme_id, target_scheme_code, target_scheme_name = scheme_candidates[0]

    # 2) 解析目标月份（传入则校验，未传则取该方案可见当前批次的最新月份）
    if assessment_month is not None and assessment_month.strip():
        target_month = assessment_month.strip()
    else:
        latest_month_row = (
            await tenant_session.execute(
                select(func.max(AssessmentResult.assessment_month))
                .join(AssessmentRunBatch, AssessmentRunBatch.id == AssessmentResult.batch_id)
                .where(
                    AssessmentRunBatch.status == AssessmentRunBatchStatus.SUCCEEDED.value,
                    AssessmentRunBatch.is_current.is_(True),
                    AssessmentResult.scheme_id == target_scheme_id,
                    scope_expr,
                )
            )
        ).scalar_one_or_none()
        if not latest_month_row:
            raise AppError(ErrorCode.NOT_FOUND, "该考核方案在当前数据范围内暂无可见月份结果")
        target_month = str(latest_month_row)

    # 3) 构造数据范围 + 当前生效批次公共过滤条件（全部聚合下推至 PostgreSQL SQL，严禁 Python 逐行汇总）
    base_where: list[ColumnElement[bool]] = [
        AssessmentRunBatch.status == AssessmentRunBatchStatus.SUCCEEDED.value,
        AssessmentRunBatch.is_current.is_(True),
        AssessmentResult.scheme_id == target_scheme_id,
        AssessmentResult.assessment_month == target_month,
        scope_expr,
    ]

    # 4) 若指定了固化部门，仅在已过数据范围的可见部门集合中匹配；范围外部门直接返回 NOT_FOUND（绝不泄露）
    department_filter_label: str | None = None
    if department is not None and department.strip():
        visible_dept_rows = (
            await tenant_session.execute(
                select(AssessmentResult.department_id, AssessmentResult.department_name)
                .join(AssessmentRunBatch, AssessmentRunBatch.id == AssessmentResult.batch_id)
                .where(*base_where)
                .distinct()
            )
        ).all()
        if not visible_dept_rows:
            raise AppError(ErrorCode.NOT_FOUND, "指定方案与月份在当前数据范围内暂无考核结果")

        dept_key = department.strip()
        dept_uuid = _parse_optional_uuid(dept_key)
        dept_lower = dept_key.lower()
        exact_depts = [
            (did, str(dname))
            for did, dname in visible_dept_rows
            if (dept_uuid is not None and did == dept_uuid) or str(dname).lower() == dept_lower
        ]
        if not exact_depts:
            fuzzy_names = {str(dname) for _did, dname in visible_dept_rows if dept_lower in str(dname).lower()}
            if len(fuzzy_names) == 1:
                only_name = next(iter(fuzzy_names))
                exact_depts = [(did, str(dname)) for did, dname in visible_dept_rows if str(dname) == only_name]
        if not exact_depts:
            raise AppError(ErrorCode.NOT_FOUND, "指定部门不在当前数据范围内或暂无考核结果")
        matched_dept_ids = tuple(dict.fromkeys(did for did, _dname in exact_depts))
        base_where.append(AssessmentResult.department_id.in_(matched_dept_ids))
        department_filter_label = exact_depts[0][1]

    # 5) 整体统计量 + 所用已发布公式元信息（单条 SQL 聚合）
    stats_row = (
        await tenant_session.execute(
            select(
                func.count(AssessmentResult.id),
                func.avg(AssessmentResult.total_score),
                func.percentile_cont(0.5).within_group(AssessmentResult.total_score.asc()),
                func.min(AssessmentResult.total_score),
                func.max(AssessmentResult.total_score),
                func.min(AssessmentFormulaVersion.version_no),
                func.min(AssessmentFormulaVersion.effective_month),
            )
            .join(AssessmentRunBatch, AssessmentRunBatch.id == AssessmentResult.batch_id)
            .join(AssessmentFormulaVersion, AssessmentFormulaVersion.id == AssessmentResult.formula_version_id)
            .where(*base_where)
        )
    ).one()
    participant_count = int(stats_row[0] or 0)
    if participant_count == 0:
        raise AppError(ErrorCode.NOT_FOUND, "指定方案与月份在当前数据范围内暂无考核结果")

    avg_score = _round_half_up(float(stats_row[1]), 2)
    med_score = _round_half_up(float(stats_row[2]), 2)
    min_score = _round_half_up(float(stats_row[3]), 2)
    max_score = _round_half_up(float(stats_row[4]), 2)
    formula_version_no = int(stats_row[5])
    formula_effective_month = str(stats_row[6])

    # 6) 得分分布（复用 dashboard_service.SCORE_BUCKET_SPECS 统一 6 档口径，SQL CASE WHEN 聚合）
    bucket_case = score_bucket_case_expr()
    bucket_rows = (
        await tenant_session.execute(
            select(bucket_case, func.count(AssessmentResult.id))
            .join(AssessmentRunBatch, AssessmentRunBatch.id == AssessmentResult.batch_id)
            .where(*base_where)
            .group_by(bucket_case)
        )
    ).all()
    bucket_counts: dict[str, int] = {str(k): int(c) for k, c in bucket_rows}
    score_bands = tuple(
        ScopedScoreBand(
            band_label=spec.label,
            count=bucket_counts.get(spec.key, 0),
            ratio=_round_half_up(bucket_counts.get(spec.key, 0) / participant_count, 4),
        )
        for spec in SCORE_BUCKET_SPECS
    )

    # 7) 各固化部门平均分汇总（SQL GROUP BY department_name）
    dept_avg_col = func.avg(AssessmentResult.total_score).label("dept_avg")
    dept_rows = (
        await tenant_session.execute(
            select(
                AssessmentResult.department_name,
                func.count(AssessmentResult.id),
                dept_avg_col,
                func.min(AssessmentResult.total_score),
                func.max(AssessmentResult.total_score),
            )
            .join(AssessmentRunBatch, AssessmentRunBatch.id == AssessmentResult.batch_id)
            .where(*base_where)
            .group_by(AssessmentResult.department_name)
            .order_by(dept_avg_col.desc(), AssessmentResult.department_name.asc())
        )
    ).all()
    department_averages = tuple(
        ScopedDepartmentAverage(
            department_name=str(dname),
            participant_count=int(dcnt),
            average_score=_round_half_up(float(davg), 2),
            min_score=_round_half_up(float(dmin), 2),
            max_score=_round_half_up(float(dmax), 2),
        )
        for dname, dcnt, davg, dmin, dmax in dept_rows
    )

    # 8) 逐指标平均分汇总（PostgreSQL LATERAL jsonb_array_elements WITH ORDINALITY 下推聚合）
    metric_elem = (
        func.jsonb_array_elements(AssessmentResult.metric_details)
        .table_valued("value", with_ordinality="ordinality")
        .lateral("metric_elem")
    )
    metric_code_expr = metric_elem.c.value.op("->>")("metric_code")
    metric_name_expr = metric_elem.c.value.op("->>")("metric_name")
    metric_score_expr = sa.cast(metric_elem.c.value.op("->>")("final_metric_score"), sa.Float())
    metric_weight_expr = sa.cast(metric_elem.c.value.op("->>")("weight"), sa.Float())
    metric_rows = (
        await tenant_session.execute(
            select(
                metric_code_expr.label("metric_code"),
                func.min(metric_name_expr).label("metric_name"),
                func.avg(metric_score_expr).label("avg_score"),
                func.min(metric_weight_expr).label("weight"),
                func.min(metric_elem.c.ordinality).label("first_ord"),
            )
            .select_from(
                sa.join(AssessmentResult, AssessmentRunBatch, AssessmentRunBatch.id == AssessmentResult.batch_id).join(
                    metric_elem, sa.true()
                )
            )
            .where(*base_where, metric_code_expr.is_not(None))
            .group_by(metric_code_expr)
            .order_by(func.min(metric_elem.c.ordinality).asc(), metric_code_expr.asc())
        )
    ).all()
    metric_averages = tuple(
        ScopedMetricAverage(
            metric_code=str(mcode),
            metric_name=str(mname),
            average_score=_round_half_up(float(str(mavg)), 2),
            weight=float(str(mweight)),
        )
        for mcode, mname, mavg, mweight, _ord in metric_rows
    )

    # 9) 匿名化最高分与最低分样例（仅拉取 LIMIT 条非 PII 列，以“员工 #1”“员工 #2”… 顺序编号）
    safe_limit = max(0, min(int(sample_limit), 10))
    top_samples: list[ScopedAnonymousSample] = []
    bottom_samples: list[ScopedAnonymousSample] = []
    if safe_limit > 0:
        top_rows = (
            await tenant_session.execute(
                select(
                    AssessmentResult.id,
                    AssessmentResult.department_name,
                    AssessmentResult.total_score,
                    AssessmentResult.rank,
                    AssessmentResult.department_rank,
                )
                .join(AssessmentRunBatch, AssessmentRunBatch.id == AssessmentResult.batch_id)
                .where(*base_where)
                .order_by(AssessmentResult.total_score.desc(), AssessmentResult.rank.asc(), AssessmentResult.id.asc())
                .limit(safe_limit)
            )
        ).all()
        seq = 0
        top_ids: list[UUID] = []
        for rid, dname, tscore, rank_val, dept_rank_val in top_rows:
            seq += 1
            top_ids.append(rid)
            top_samples.append(
                ScopedAnonymousSample(
                    employee_label=f"员工 #{seq}",
                    department_name=str(dname),
                    total_score=_round_half_up(float(tscore), 2),
                    rank=int(rank_val),
                    department_rank=int(dept_rank_val),
                )
            )
        if participant_count > len(top_ids):
            bottom_where = list(base_where)
            if top_ids:
                bottom_where.append(AssessmentResult.id.notin_(tuple(top_ids)))
            bottom_rows = (
                await tenant_session.execute(
                    select(
                        AssessmentResult.department_name,
                        AssessmentResult.total_score,
                        AssessmentResult.rank,
                        AssessmentResult.department_rank,
                    )
                    .join(AssessmentRunBatch, AssessmentRunBatch.id == AssessmentResult.batch_id)
                    .where(*bottom_where)
                    .order_by(
                        AssessmentResult.total_score.asc(),
                        AssessmentResult.rank.desc(),
                        AssessmentResult.id.desc(),
                    )
                    .limit(safe_limit)
                )
            ).all()
            for dname, tscore, rank_val, dept_rank_val in bottom_rows:
                seq += 1
                bottom_samples.append(
                    ScopedAnonymousSample(
                        employee_label=f"员工 #{seq}",
                        department_name=str(dname),
                        total_score=_round_half_up(float(tscore), 2),
                        rank=int(rank_val),
                        department_rank=int(dept_rank_val),
                    )
                )

    return ScopedAssessmentResultsSummary(
        scheme_code=target_scheme_code,
        scheme_name=target_scheme_name,
        assessment_month=target_month,
        department_filter=department_filter_label,
        formula_version_no=formula_version_no,
        formula_effective_month=formula_effective_month,
        participant_count=participant_count,
        average_score=avg_score,
        median_score=med_score,
        min_score=min_score,
        max_score=max_score,
        score_bands=score_bands,
        department_averages=department_averages,
        metric_averages=metric_averages,
        top_samples=tuple(top_samples),
        bottom_samples=tuple(bottom_samples),
    )


async def _resolve_published_formula_for_explain(
    tenant_session: AsyncSession,
    *,
    scheme_id: UUID,
    clean_month: str | None,
    result_scope_expr: ColumnElement[bool],
) -> AssessmentFormulaVersion | None:
    """定位某方案对应的已发布公式版本：若指定月份且有可见当前批次则优先用批次所依据版本，否则取最新已发布版本。"""
    if clean_month is not None:
        batch_formula_id = (
            await tenant_session.execute(
                select(AssessmentRunBatch.formula_version_id)
                .join(AssessmentResult, AssessmentResult.batch_id == AssessmentRunBatch.id)
                .where(
                    AssessmentRunBatch.scheme_id == scheme_id,
                    AssessmentRunBatch.assessment_month == clean_month,
                    AssessmentRunBatch.status == AssessmentRunBatchStatus.SUCCEEDED.value,
                    AssessmentRunBatch.is_current.is_(True),
                    result_scope_expr,
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if batch_formula_id is not None:
            found = await tenant_session.get(AssessmentFormulaVersion, batch_formula_id)
            if found is not None:
                return found
        return (
            await tenant_session.execute(
                select(AssessmentFormulaVersion)
                .where(
                    AssessmentFormulaVersion.scheme_id == scheme_id,
                    AssessmentFormulaVersion.status == AssessmentFormulaVersionStatus.PUBLISHED.value,
                    AssessmentFormulaVersion.effective_month <= clean_month,
                )
                .order_by(
                    AssessmentFormulaVersion.effective_month.desc(),
                    AssessmentFormulaVersion.version_no.desc(),
                )
                .limit(1)
            )
        ).scalar_one_or_none()

    return (
        await tenant_session.execute(
            select(AssessmentFormulaVersion)
            .where(
                AssessmentFormulaVersion.scheme_id == scheme_id,
                AssessmentFormulaVersion.status == AssessmentFormulaVersionStatus.PUBLISHED.value,
            )
            .order_by(
                AssessmentFormulaVersion.effective_month.desc(),
                AssessmentFormulaVersion.version_no.desc(),
            )
            .limit(1)
        )
    ).scalar_one_or_none()


def _match_metric_in_formula(
    formula_def: FormulaDefinition,
    indicator_key: str,
) -> tuple[MetricDefinition | None, bool]:
    """在公式定义中按编码或名称匹配指标，返回 (命中的指标, 是否为精确匹配)。"""
    for metric in formula_def.metrics:
        if metric.code.lower() == indicator_key or metric.name.lower() == indicator_key:
            return metric, True
    fuzzy_metrics = [
        metric
        for metric in formula_def.metrics
        if indicator_key in metric.name.lower() or indicator_key in metric.code.lower()
    ]
    if len(fuzzy_metrics) == 1:
        return fuzzy_metrics[0], False
    return None, False


# 不注册为 AI 工具：只读 AI 工具 assessment_indicator_explain 的底层受限规则解释服务（零员工个人数据）。
async def explain_scoped_assessment_indicator(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    indicator: str,
    scheme: str | None = None,
    assessment_month: str | None = None,
) -> ScopedAssessmentIndicatorExplanation:
    """按当前用户数据范围定位可见已发布考核公式中的指定指标，返回中文计算规则说明（不含员工个人数据）。"""
    aligned_ctx = await align_read_grants_to_snapshot(ctx, tenant_session, platform_session=platform_session)
    if not has_permission_anywhere(aligned_ctx, ASSESSMENT_RESULT_READ):
        raise AppError(ErrorCode.PERMISSION_DENIED, "无权查看考核指标解释")

    result_scope_expr = scope_filter(
        aligned_ctx,
        ASSESSMENT_RESULT_READ,
        domain_column=AssessmentResult.department_id,
        owner_column=AssessmentResult.employee_id,
    )
    scheme_dept_scope_expr = scope_filter(
        aligned_ctx,
        ASSESSMENT_RESULT_READ,
        domain_column=AssessmentScheme.department_id,
        owner_column=AssessmentScheme.owner_employee_id,
    )
    has_visible_result_expr = sa.exists(
        select(sa.literal(1))
        .select_from(AssessmentResult)
        .join(AssessmentRunBatch, AssessmentRunBatch.id == AssessmentResult.batch_id)
        .where(
            AssessmentResult.scheme_id == AssessmentScheme.id,
            AssessmentRunBatch.status == AssessmentRunBatchStatus.SUCCEEDED.value,
            result_scope_expr,
        )
    )
    has_published_formula_expr = sa.exists(
        select(sa.literal(1)).where(
            AssessmentFormulaVersion.scheme_id == AssessmentScheme.id,
            AssessmentFormulaVersion.status == AssessmentFormulaVersionStatus.PUBLISHED.value,
        )
    )

    visible_schemes = (
        await tenant_session.execute(
            select(AssessmentScheme.id, AssessmentScheme.code, AssessmentScheme.name)
            .where(
                has_published_formula_expr,
                or_(has_visible_result_expr, scheme_dept_scope_expr),
            )
            .order_by(AssessmentScheme.name.asc(), AssessmentScheme.code.asc())
        )
    ).all()

    if not visible_schemes:
        raise AppError(ErrorCode.NOT_FOUND, "当前范围内暂无已发布公式的考核方案")

    scheme_candidates = [(sid, str(scode), str(sname)) for sid, scode, sname in visible_schemes]
    clean_month = assessment_month.strip() if assessment_month is not None and assessment_month.strip() else None
    clean_indicator = indicator.strip()
    ind_key = clean_indicator.lower()

    target_scheme_code: str
    target_scheme_name: str
    formula_ver: AssessmentFormulaVersion | None
    formula_def: FormulaDefinition | None
    matched_metric: MetricDefinition | None

    if scheme is not None and scheme.strip():
        matched_scheme = _match_scheme_candidate(scheme, scheme_candidates)
        if matched_scheme is None:
            raise AppError(ErrorCode.NOT_FOUND, "考核方案不存在或不在当前可见范围内")
        target_scheme_id, target_scheme_code, target_scheme_name = matched_scheme
        formula_ver = await _resolve_published_formula_for_explain(
            tenant_session,
            scheme_id=target_scheme_id,
            clean_month=clean_month,
            result_scope_expr=result_scope_expr,
        )
        if formula_ver is None:
            raise AppError(ErrorCode.NOT_FOUND, "未找到该方案对应的已发布公式版本")
        formula_def = _parse_formula_definition(formula_ver.formula_definition)
        if formula_def is None or not formula_def.metrics:
            raise AppError(ErrorCode.NOT_FOUND, "已发布公式版本缺少有效指标定义")
        matched_metric, _is_exact = _match_metric_in_formula(formula_def, ind_key)
        if matched_metric is None:
            available = "、".join(f"{m.name}（{m.code}）" for m in formula_def.metrics)
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                f"方案「{target_scheme_name}」中未找到指标「{clean_indicator}」，可选指标：{available}",
            )
    else:
        # 未指定方案时遍历全部可见方案及其适用已发布公式版本，避免仅检索按名称排序的首个方案
        all_matches: list[tuple[str, str, AssessmentFormulaVersion, FormulaDefinition, MetricDefinition, bool]] = []
        any_formula_found = False
        available_summary: list[str] = []
        for cand_id, cand_code, cand_name in scheme_candidates:
            cand_ver = await _resolve_published_formula_for_explain(
                tenant_session,
                scheme_id=cand_id,
                clean_month=clean_month,
                result_scope_expr=result_scope_expr,
            )
            if cand_ver is None:
                continue
            cand_def = _parse_formula_definition(cand_ver.formula_definition)
            if cand_def is None or not cand_def.metrics:
                continue
            any_formula_found = True
            cand_metrics_text = "、".join(f"{m.name}（{m.code}）" for m in cand_def.metrics)
            available_summary.append(f"「{cand_name}」：{cand_metrics_text}")
            cand_metric, is_exact = _match_metric_in_formula(cand_def, ind_key)
            if cand_metric is not None:
                all_matches.append((cand_code, cand_name, cand_ver, cand_def, cand_metric, is_exact))

        if not any_formula_found:
            raise AppError(ErrorCode.NOT_FOUND, "未找到该月份对应的已发布公式版本")

        exact_matches = [m for m in all_matches if m[5]]
        effective_matches = exact_matches if exact_matches else all_matches

        if len(effective_matches) > 1:
            scheme_names_text = "、".join(f"「{m[1]}（{m[0]}）」" for m in effective_matches)
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                f"多个可见考核方案中均存在指标「{clean_indicator}」：{scheme_names_text}，请指定具体考核方案名称或编码后重试",
            )
        if not effective_matches:
            avail_part = f"，当前可见方案指标：{'；'.join(available_summary)}" if available_summary else ""
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                f"在全部可见考核方案中未找到指标「{clean_indicator}」{avail_part}",
            )
        target_scheme_code, target_scheme_name, formula_ver, formula_def, matched_metric, _ = effective_matches[0]

    input_by_col = {inp.column_name: inp for inp in formula_def.inputs}
    input_labels = {inp.column_name: inp.label for inp in formula_def.inputs}
    metric_scale = (
        matched_metric.precision_scale if matched_metric.precision_scale is not None else formula_def.precision_scale
    )

    input_columns = tuple(
        ScopedIndicatorInputColumn(
            column_name=col,
            label=input_labels.get(col, col),
            required=input_by_col[col].required if col in input_by_col else True,
        )
        for col in matched_metric.input_columns
        if col.lower() not in IDENTITY_INPUT_COLUMNS
    )

    step_explanations = tuple(
        explain_metric_definition_steps(
            steps=matched_metric.steps,
            input_labels=input_labels,
            precision_scale=metric_scale,
        )
    )

    norm_note = "按有效权重之和归一化" if formula_def.total_score.normalize_weights else "按各指标权重直接加权求和"
    bounds_note = _format_cap_floor_bounds(
        formula_def.total_score.min_total_score,
        formula_def.total_score.max_total_score,
    )
    total_score_rule = (
        f"总分汇总方式：{norm_note}；总分上下界：{bounds_note}；结果保留 {formula_def.precision_scale} 位小数。"
    )

    return ScopedAssessmentIndicatorExplanation(
        scheme_code=target_scheme_code,
        scheme_name=target_scheme_name,
        formula_version_no=int(formula_ver.version_no),
        formula_effective_month=str(formula_ver.effective_month),
        assessment_month=clean_month,
        metric_code=matched_metric.code,
        metric_name=matched_metric.name,
        weight=float(matched_metric.weight),
        precision_scale=int(metric_scale),
        normalize_weights=bool(formula_def.total_score.normalize_weights),
        input_columns=input_columns,
        source_excerpt=matched_metric.source_excerpt,
        steps=step_explanations,
        total_score_rule=total_score_rule,
    )


__all__ = [
    "ASSESSMENT_RESULT_EXPORT_DATA_SOURCE",
    "ASSESSMENT_RESULT_EXPORT_SOURCE_KEY",
    "ASSESSMENT_RESULT_EXPORT_TASK_KIND",
    "IDENTITY_INPUT_COLUMNS",
    "AssessmentResultExportDataSource",
    "ScopedAnonymousSample",
    "ScopedAssessmentIndicatorExplanation",
    "ScopedAssessmentResultsSummary",
    "ScopedDepartmentAverage",
    "ScopedIndicatorInputColumn",
    "ScopedIndicatorStepExplanation",
    "ScopedMetricAverage",
    "ScopedScoreBand",
    "build_assessment_result_filter_clause",
    "create_assessment_result_export",
    "download_assessment_result_export",
    "explain_metric_calculation_steps",
    "explain_metric_definition_steps",
    "explain_scoped_assessment_indicator",
    "get_assessment_result_detail",
    "get_assessment_result_export",
    "list_assessment_result_options",
    "list_assessment_results",
    "load_scoped_assessment_result_detail",
    "project_assessment_result_row",
    "retry_assessment_result_export",
    "summarize_scoped_assessment_results",
]
