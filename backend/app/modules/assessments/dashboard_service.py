"""月度考核看板聚合与联动筛选选项服务（v2 #217）。

不注册为 AI 工具：
- 本模块面向考核看板页提供高密度的结构化聚合统计
  （KPI 汇总、上月环比、10 分一档得分分布、固化部门平均分对比与近 12 个月趋势）；
- 面向管理者的只读 AI 考核结果摘要与指标解释工具将在后续工单 #218 中按
  assessment:result:read 及匿名化外发白名单独立注册。
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Final
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy import ColumnElement, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.authorization import TenantContext, align_read_grants_to_snapshot, scope_filter
from app.auth.permissions import ASSESSMENT_DASHBOARD_READ
from app.core.config_registry import ANALYSIS_MIN_GROUP_SIZE_KEY
from app.core.config_store import get_tenant_config_value
from app.db.tenant.assessments import (
    AssessmentFormulaVersion,
    AssessmentResult,
    AssessmentRunBatch,
    AssessmentRunBatchStatus,
    AssessmentScheme,
)
from app.engine.analytics.privacy import suppressed
from app.modules.assessments.schemas import (
    AssessmentDashboardDepartmentAverage,
    AssessmentDashboardKpiSummary,
    AssessmentDashboardMonthlyTrendPoint,
    AssessmentDashboardOptionsResponse,
    AssessmentDashboardResponse,
    AssessmentDashboardScoreBucket,
    AssessmentResultBatchSummary,
    AssessmentResultSchemeOption,
    AssessmentScoreBucketKey,
)

DASHBOARD_TREND_MONTHS: Final[int] = 12


@dataclass(frozen=True, slots=True)
class ScoreBucketSpec:
    key: AssessmentScoreBucketKey
    label: str
    min_score: float | None
    max_score: float | None


# 每 10 分一档的标准分档定义（规格“默认每 10 分一档”；无间隙覆盖全部实数得分，供考核看板与 AI 汇总共用）：
# lt_10: (-inf, 10)，10_19 … 80_89: [n, n+10)，90_100: [90, 100]，gt_100: (100, +inf)（总分可因加分项超过 100）
SCORE_BUCKET_SPECS: Final[tuple[ScoreBucketSpec, ...]] = (
    ScoreBucketSpec(key="lt_10", label="10 分以下", min_score=None, max_score=10.0),
    ScoreBucketSpec(key="10_19", label="10–19 分", min_score=10.0, max_score=20.0),
    ScoreBucketSpec(key="20_29", label="20–29 分", min_score=20.0, max_score=30.0),
    ScoreBucketSpec(key="30_39", label="30–39 分", min_score=30.0, max_score=40.0),
    ScoreBucketSpec(key="40_49", label="40–49 分", min_score=40.0, max_score=50.0),
    ScoreBucketSpec(key="50_59", label="50–59 分", min_score=50.0, max_score=60.0),
    ScoreBucketSpec(key="60_69", label="60–69 分", min_score=60.0, max_score=70.0),
    ScoreBucketSpec(key="70_79", label="70–79 分", min_score=70.0, max_score=80.0),
    ScoreBucketSpec(key="80_89", label="80–89 分", min_score=80.0, max_score=90.0),
    ScoreBucketSpec(key="90_100", label="90–100 分", min_score=90.0, max_score=100.0),
    ScoreBucketSpec(key="gt_100", label="100 分以上", min_score=100.0, max_score=None),
)


def score_bucket_case_expr() -> sa.Label[str]:
    """返回与 SCORE_BUCKET_SPECS 完全一致的 SQL CASE WHEN 分档键表达式。"""
    whens: list[tuple[ColumnElement[bool], str]] = []
    for spec in SCORE_BUCKET_SPECS:
        if spec.key == "90_100":
            whens.append((AssessmentResult.total_score <= 100, spec.key))
        elif spec.max_score is not None:
            whens.append((AssessmentResult.total_score < spec.max_score, spec.key))
    return sa.case(*whens, else_="gt_100").label("bucket_key")


def shift_year_month(year_month: str, delta_months: int) -> str:
    """将 YYYY-MM 按自然月偏移 delta_months（可为负），返回新的 YYYY-MM。"""
    year_str, month_str = year_month.split("-", 1)
    total_months = int(year_str) * 12 + (int(month_str) - 1) + delta_months
    next_year, zero_based_month = divmod(total_months, 12)
    return f"{next_year:04d}-{zero_based_month + 1:02d}"


def group_threshold(ctx: TenantContext) -> int:
    value = get_tenant_config_value(ANALYSIS_MIN_GROUP_SIZE_KEY, ctx.tenant_id)
    if type(value) is not int or value < 5:
        raise RuntimeError("统计最少人数配置无效")
    return value


def _round_score(value: Decimal | float | int | str) -> float:
    """看板分数统一按四舍五入保留两位（与结果列表、下钻的 ROUND_HALF_UP 口径一致，不用内置银行家舍入）。"""
    return float(Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _score_delta(current: float, previous: float) -> float:
    return _round_score(Decimal(str(current)) - Decimal(str(previous)))


def assessment_result_owner_column() -> ColumnElement[Any]:
    """考核结果不设“本人”归属列：主人拍板本期不做员工本人查看，“仅本人”数据范围看不到任何结果。

    与 org.service 部门查询一致，用恒为 NULL 的 UUID 字面量作为 owner_column，使 self 范围恒不命中；
    逐行判定与字段策略同样传 owner_employee_id=None。
    """
    return sa.literal(None, type_=sa.Uuid())


def _dashboard_scope_expr(ctx: TenantContext) -> ColumnElement[bool]:
    return scope_filter(
        ctx,
        ASSESSMENT_DASHBOARD_READ,
        domain_column=AssessmentResult.department_id,
        owner_column=assessment_result_owner_column(),
    )


def _empty_dashboard_response(
    *,
    scheme_id: UUID | None = None,
    assessment_month: str | None = None,
) -> AssessmentDashboardResponse:
    return AssessmentDashboardResponse(
        has_data=False,
        scheme_id=scheme_id,
        scheme_code=None,
        scheme_name=None,
        assessment_month=assessment_month,
        batch=None,
        kpi=AssessmentDashboardKpiSummary(participant_count=0),
        score_distribution=[],
        department_averages=[],
        monthly_trend=[],
    )


@dataclass(frozen=True, slots=True)
class _AggregatedMonthStats:
    participant_count: int
    avg_score: float | None
    median_score: float | None
    max_score: float | None
    min_score: float | None


async def _query_month_stats(
    tenant_session: AsyncSession,
    *,
    scheme_id: UUID,
    assessment_month: str,
    scope_expr: ColumnElement[bool],
) -> _AggregatedMonthStats:
    row = (
        await tenant_session.execute(
            select(
                func.count(sa.distinct(AssessmentResult.employee_id)),
                func.avg(AssessmentResult.total_score),
                func.percentile_cont(0.5).within_group(AssessmentResult.total_score.asc()),
                func.max(AssessmentResult.total_score),
                func.min(AssessmentResult.total_score),
            )
            .join(AssessmentRunBatch, AssessmentRunBatch.id == AssessmentResult.batch_id)
            .where(
                AssessmentRunBatch.status == AssessmentRunBatchStatus.SUCCEEDED.value,
                AssessmentRunBatch.is_current.is_(True),
                AssessmentResult.scheme_id == scheme_id,
                AssessmentResult.assessment_month == assessment_month,
                scope_expr,
            )
        )
    ).one()
    count = int(row[0] or 0)
    if count == 0:
        return _AggregatedMonthStats(
            participant_count=0,
            avg_score=None,
            median_score=None,
            max_score=None,
            min_score=None,
        )
    return _AggregatedMonthStats(
        participant_count=count,
        avg_score=_round_score(row[1]),
        median_score=_round_score(row[2]),
        max_score=_round_score(row[3]),
        min_score=_round_score(row[4]),
    )


# 不注册为 AI 工具：看板筛选联动选项仅供前端考核看板页方案/月份选择器使用，受 assessment:dashboard:read 与数据范围过滤。
async def list_assessment_dashboard_options(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    scheme_id: UUID | None = None,
) -> AssessmentDashboardOptionsResponse:
    """查询当前调用人在 assessment:dashboard:read 数据范围内可见的考核方案与当前生效月份清单。"""
    aligned_ctx = await align_read_grants_to_snapshot(ctx, tenant_session, platform_session=platform_session)
    scope_expr = _dashboard_scope_expr(aligned_ctx)

    scheme_rows = (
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
            .order_by(AssessmentScheme.name.asc(), AssessmentScheme.code.asc())
        )
    ).all()

    schemes = [
        AssessmentResultSchemeOption(id=sid, code=str(code), name=str(name)) for sid, code, name, _ in scheme_rows
    ]
    visible_scheme_ids = {s.id for s in schemes}

    default_scheme_id: UUID | None = None
    if scheme_id is not None and scheme_id in visible_scheme_ids:
        default_scheme_id = scheme_id
    elif scheme_rows:
        # 优先推荐最新有当前生效数据的方案（同月按方案名称、编码稳定排序）
        latest_row = max(scheme_rows, key=lambda r: (str(r[3]),))
        latest_month_max = str(latest_row[3])
        candidates = [r for r in scheme_rows if str(r[3]) == latest_month_max]
        default_scheme_id = candidates[0][0]

    month_stmt = (
        select(AssessmentResult.assessment_month)
        .join(AssessmentRunBatch, AssessmentRunBatch.id == AssessmentResult.batch_id)
        .where(
            AssessmentRunBatch.status == AssessmentRunBatchStatus.SUCCEEDED.value,
            AssessmentRunBatch.is_current.is_(True),
            scope_expr,
        )
    )
    # 月份始终按实际选定的方案查询：传入不可见方案时已回落到默认方案，月份也必须跟随，避免方案与月份错配
    if default_scheme_id is not None:
        month_stmt = month_stmt.where(AssessmentResult.scheme_id == default_scheme_id)

    months = [
        str(m)
        for m in (
            await tenant_session.execute(month_stmt.distinct().order_by(AssessmentResult.assessment_month.desc()))
        )
        .scalars()
        .all()
    ]

    default_month = months[0] if months else None
    return AssessmentDashboardOptionsResponse(
        schemes=schemes,
        months=months,
        default_scheme_id=default_scheme_id,
        default_month=default_month,
    )


# 不注册为 AI 工具：看板聚合面向前端可视化图表；只读 AI 考核摘要与指标解释工具将在 #218 中独立注册。
async def get_assessment_dashboard(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    scheme_id: UUID | None = None,
    assessment_month: str | None = None,
) -> AssessmentDashboardResponse:
    """按调用人数据范围基于当前生效批次聚合考核看板（KPI 与环比、10 分分布、固化部门对比、近 12 个月趋势）。"""
    aligned_ctx = await align_read_grants_to_snapshot(ctx, tenant_session, platform_session=platform_session)
    scope_expr = _dashboard_scope_expr(aligned_ctx)

    resolved_scheme_id = scheme_id
    resolved_month = assessment_month

    # 未显式传参时，自动定位调用人数据范围内最新有当前生效批次结果的方案与月份
    if resolved_scheme_id is None or resolved_month is None:
        latest_stmt = (
            select(AssessmentResult.scheme_id, AssessmentResult.assessment_month)
            .join(AssessmentRunBatch, AssessmentRunBatch.id == AssessmentResult.batch_id)
            .join(AssessmentScheme, AssessmentScheme.id == AssessmentResult.scheme_id)
            .where(
                AssessmentRunBatch.status == AssessmentRunBatchStatus.SUCCEEDED.value,
                AssessmentRunBatch.is_current.is_(True),
                scope_expr,
            )
        )
        if resolved_scheme_id is not None:
            latest_stmt = latest_stmt.where(AssessmentResult.scheme_id == resolved_scheme_id)
        if resolved_month is not None:
            latest_stmt = latest_stmt.where(AssessmentResult.assessment_month == resolved_month)

        latest_match = (
            await tenant_session.execute(
                latest_stmt.order_by(
                    AssessmentResult.assessment_month.desc(),
                    AssessmentScheme.name.asc(),
                    AssessmentScheme.code.asc(),
                ).limit(1)
            )
        ).first()
        if latest_match is None:
            return _empty_dashboard_response(
                scheme_id=resolved_scheme_id,
                assessment_month=resolved_month,
            )
        resolved_scheme_id = latest_match[0]
        resolved_month = str(latest_match[1])

    assert resolved_scheme_id is not None
    assert resolved_month is not None

    # 1) 当月 KPI 聚合（单条 SQL 聚合，严禁 Python 逐行循环）
    curr_stats = await _query_month_stats(
        tenant_session,
        scheme_id=resolved_scheme_id,
        assessment_month=resolved_month,
        scope_expr=scope_expr,
    )
    if curr_stats.participant_count == 0:
        return _empty_dashboard_response(
            scheme_id=resolved_scheme_id,
            assessment_month=resolved_month,
        )

    threshold = group_threshold(aligned_ctx)
    if suppressed(curr_stats.participant_count, threshold):
        result = _empty_dashboard_response(scheme_id=resolved_scheme_id, assessment_month=resolved_month)
        result.has_data = True
        result.suppressed = True
        result.kpi.participant_count = None
        result.protected_sections = ["distribution", "departments", "trend", "comparison"]
        result.protected_months = [resolved_month]
        return result

    # 2) 命中的当前生效批次与方案元信息（仅当数据范围内有可见行后才读取，杜绝跨租户/域外存在性泄露）
    batch_row = (
        await tenant_session.execute(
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
                AssessmentRunBatch.scheme_id == resolved_scheme_id,
                AssessmentRunBatch.assessment_month == resolved_month,
                AssessmentRunBatch.status == AssessmentRunBatchStatus.SUCCEEDED.value,
                AssessmentRunBatch.is_current.is_(True),
            )
            .limit(1)
        )
    ).first()
    if batch_row is None:
        return _empty_dashboard_response(
            scheme_id=resolved_scheme_id,
            assessment_month=resolved_month,
        )
    batch, scheme_code, scheme_name, formula_eff, formula_ver_no = batch_row
    batch_summary = AssessmentResultBatchSummary(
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

    # 3) 上月同口径 KPI（用于环比增量 MoM；同一方案、同一调用人数据范围、当前生效批次）
    prev_month = shift_year_month(resolved_month, -1)
    prev_stats = await _query_month_stats(
        tenant_session,
        scheme_id=resolved_scheme_id,
        assessment_month=prev_month,
        scope_expr=scope_expr,
    )
    has_prev = not suppressed(prev_stats.participant_count, threshold)
    assert curr_stats.avg_score is not None
    assert curr_stats.median_score is not None
    assert curr_stats.max_score is not None
    assert curr_stats.min_score is not None
    kpi = AssessmentDashboardKpiSummary(
        participant_count=curr_stats.participant_count,
        avg_score=curr_stats.avg_score,
        median_score=curr_stats.median_score,
        max_score=curr_stats.max_score,
        min_score=curr_stats.min_score,
        previous_month=prev_month if has_prev else None,
        previous_participant_count=prev_stats.participant_count if has_prev else None,
        participant_count_delta=(curr_stats.participant_count - prev_stats.participant_count) if has_prev else None,
        previous_avg_score=prev_stats.avg_score if has_prev else None,
        avg_score_delta=(
            _score_delta(curr_stats.avg_score, prev_stats.avg_score)
            if has_prev and prev_stats.avg_score is not None
            else None
        ),
        previous_median_score=prev_stats.median_score if has_prev else None,
        median_score_delta=(
            _score_delta(curr_stats.median_score, prev_stats.median_score)
            if has_prev and prev_stats.median_score is not None
            else None
        ),
        previous_max_score=prev_stats.max_score if has_prev else None,
        max_score_delta=(
            _score_delta(curr_stats.max_score, prev_stats.max_score)
            if has_prev and prev_stats.max_score is not None
            else None
        ),
        previous_min_score=prev_stats.min_score if has_prev else None,
        min_score_delta=(
            _score_delta(curr_stats.min_score, prev_stats.min_score)
            if has_prev and prev_stats.min_score is not None
            else None
        ),
    )

    # 4) 得分分布（每 10 分一档，SQL CASE WHEN 分组聚合）
    bucket_case = score_bucket_case_expr()
    bucket_rows = (
        await tenant_session.execute(
            select(bucket_case, func.count(sa.distinct(AssessmentResult.employee_id)))
            .where(
                AssessmentResult.batch_id == batch.id,
                scope_expr,
            )
            .group_by(bucket_case)
        )
    ).all()
    bucket_counts: dict[str, int] = {str(k): int(c) for k, c in bucket_rows}
    score_distribution = [
        AssessmentDashboardScoreBucket(
            key=spec.key,
            label=spec.label,
            min_score=spec.min_score,
            max_score=spec.max_score,
            count=bucket_counts.get(spec.key, 0),
            ratio=round(bucket_counts.get(spec.key, 0) / curr_stats.participant_count, 4),
        )
        for spec in SCORE_BUCKET_SPECS
    ]

    # 5) 固化部门平均分对比（SQL GROUP BY department_id，按平均分降序）
    dept_avg_col = func.avg(AssessmentResult.total_score).label("dept_avg")
    dept_cnt_col = func.count(sa.distinct(AssessmentResult.employee_id)).label("dept_cnt")
    dept_name_col = func.max(AssessmentResult.department_name).label("dept_name")
    dept_rows = (
        await tenant_session.execute(
            select(
                AssessmentResult.department_id,
                dept_name_col,
                dept_cnt_col,
                dept_avg_col,
                func.max(AssessmentResult.total_score),
                func.min(AssessmentResult.total_score),
            )
            .where(
                AssessmentResult.batch_id == batch.id,
                scope_expr,
            )
            .group_by(AssessmentResult.department_id)
            .order_by(
                dept_avg_col.desc(),
                dept_cnt_col.desc(),
                dept_name_col.asc(),
                AssessmentResult.department_id.asc(),
            )
        )
    ).all()
    department_averages = [
        AssessmentDashboardDepartmentAverage(
            department_id=did,
            department_name=str(dname),
            participant_count=int(dcnt),
            avg_score=_round_score(davg),
            max_score=_round_score(dmax),
            min_score=_round_score(dmin),
        )
        for did, dname, dcnt, davg, dmax, dmin in dept_rows
    ]

    # 6) 近 12 个月平均分趋势（窗口 [resolved_month - 11 个月, resolved_month]，逐月按当前生效批次与数据范围过滤）
    trend_start_month = shift_year_month(resolved_month, -(DASHBOARD_TREND_MONTHS - 1))
    trend_rows = (
        await tenant_session.execute(
            select(
                AssessmentResult.assessment_month,
                func.avg(AssessmentResult.total_score),
                func.percentile_cont(0.5).within_group(AssessmentResult.total_score.asc()),
                func.count(sa.distinct(AssessmentResult.employee_id)),
            )
            .join(AssessmentRunBatch, AssessmentRunBatch.id == AssessmentResult.batch_id)
            .where(
                AssessmentRunBatch.status == AssessmentRunBatchStatus.SUCCEEDED.value,
                AssessmentRunBatch.is_current.is_(True),
                AssessmentResult.scheme_id == resolved_scheme_id,
                AssessmentResult.assessment_month >= trend_start_month,
                AssessmentResult.assessment_month <= resolved_month,
                scope_expr,
            )
            .group_by(AssessmentResult.assessment_month)
            .order_by(AssessmentResult.assessment_month.asc())
        )
    ).all()
    monthly_trend = [
        AssessmentDashboardMonthlyTrendPoint(
            assessment_month=str(month),
            avg_score=_round_score(avg_val),
            median_score=_round_score(median_val),
            participant_count=int(cnt),
        )
        for month, avg_val, median_val, cnt in trend_rows
        if not suppressed(int(cnt), threshold)
    ]

    # 整个分区同时隐藏，避免总数减去其余组推回小组，也避免排序泄露。
    result = AssessmentDashboardResponse(
        has_data=True,
        scheme_id=resolved_scheme_id,
        scheme_code=str(scheme_code),
        scheme_name=str(scheme_name),
        assessment_month=resolved_month,
        batch=batch_summary,
        kpi=kpi,
        score_distribution=score_distribution,
        department_averages=department_averages,
        monthly_trend=monthly_trend,
    )

    if any(suppressed(n, threshold) for n in bucket_counts.values()):
        result.score_distribution = []
        result.protected_sections.append("distribution")
    if any(suppressed(dept.participant_count, threshold) for dept in department_averages):
        result.department_averages = []
        result.protected_sections.append("departments")
    if len(monthly_trend) != len(trend_rows):
        result.protected_sections.append("trend")
        result.protected_months = [str(month) for month, _, _, count in trend_rows if suppressed(int(count), threshold)]
    if not has_prev and prev_stats.participant_count:
        result.protected_sections.append("comparison")
    return result


__all__ = [
    "DASHBOARD_TREND_MONTHS",
    "SCORE_BUCKET_SPECS",
    "ScoreBucketSpec",
    "assessment_result_owner_column",
    "get_assessment_dashboard",
    "list_assessment_dashboard_options",
    "score_bucket_case_expr",
    "shift_year_month",
]
