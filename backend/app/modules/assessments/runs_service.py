"""月度考核正式计算批次服务与异步执行流水线（v2 #213）。

不注册为 AI 工具：
- 发起正式计算会触发外部只读业务库全量取数、写租户 Parquet 快照与变更计算批次状态，不在已签定只读 AI 工具清单内；
- 计算批次列表、详情与方案选项仅面向具备 assessment:run:execute 权限的运维/考核计算专员；
- 面向管理者的只读考核结果摘要与指标解释 AI 工具将在后续工单 #218 中按 assessment:result:read 独立实现。
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Final
from uuid import UUID, uuid4

import polars as pl
import sqlalchemy as sa
from sqlalchemy import ColumnElement, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.auth.authorization import (
    TenantContext,
    align_read_grants_to_snapshot,
    authorize_record,
    denied_domains,
    has_permission_anywhere,
    is_permission_denied_in_domain,
    scope_filter,
)
from app.auth.guard import UtcClock, enter_tenant_write_guard, read_clock, utc_now
from app.auth.object_access import check_object_access, list_granted_object_ids
from app.auth.permissions import ASSESSMENT_RUN_EXECUTE
from app.auth.tenant_audit import (
    TenantAuditAction,
    TenantAuditActorType,
    TenantAuditOutcome,
    write_tenant_audit,
)
from app.core.config_store import ensure_tenant_config_loaded
from app.core.errors import AppError, ErrorCode
from app.core.pagination import clamp_page_size
from app.core.secret_box import SecretBox
from app.core.settings import Settings
from app.db.platform.tenants import TenantMembership, TenantMembershipStatus
from app.db.tenant.assessments import (
    AssessmentFormulaVersion,
    AssessmentFormulaVersionStatus,
    AssessmentResult,
    AssessmentRunBatch,
    AssessmentRunBatchStatus,
    AssessmentScheme,
    AssessmentSchemeStatus,
)
from app.db.tenant.data_sources import DataSourceStatus, TenantDataSource
from app.db.tenant.departments import Department
from app.db.tenant.employees import Employee, EmployeeType
from app.db.tenant.files import FileCategory
from app.db.tenant.object_grants import ObjectGrantObjectType
from app.engine.formulas.models import FormulaDefinition
from app.engine.operators.builtins import ranking_exprs
from app.engine.runner import AssessmentRunResult, run_assessment
from app.engine.sources.snapshot import verify_and_scan_parquet, write_parquet_snapshot
from app.engine.sources.validator import (
    InputValidationIssue,
    MonthlyBaselineSummary,
    ValidationDimension,
    build_baseline_summary,
    validate_assessment_input,
)
from app.modules.assessments.dashboard_service import shift_year_month
from app.modules.assessments.schemas import (
    ASSESSMENT_RUN_EXECUTE_TASK_NAME,
    AssessmentRunBatchDetail,
    AssessmentRunBatchItem,
    AssessmentRunBatchListResponse,
    AssessmentRunExecutePayload,
    AssessmentRunFetchConfigSnapshot,
    AssessmentRunSchemeOption,
    AssessmentRunSchemeOptionsResponse,
    LaunchAssessmentRunRequest,
    ListAssessmentRunsQuery,
)
from app.modules.data_sources import service as data_sources_service
from app.modules.files import service as files_service
from app.notifications.links import LinkTarget, NotificationLink
from app.notifications.notify import EmployeeRecipient, notify
from app.notifications.templates import TemplateCode
from app.tasks.dispatch import (
    TaskCenterMeta,
    enqueue_tenant_task,
    is_platform_task_job_abandoned,
    mark_failed,
    report_progress,
)
from app.tenancy import TenantEnginePool, open_tenant_session

logger = logging.getLogger(__name__)

_SCHEME_NOT_FOUND_MSG: Final[str] = "考核方案不存在"
_BATCH_NOT_FOUND_MSG: Final[str] = "计算批次不存在"
_SERVICE_ACCOUNT_RUN_FORBIDDEN_MSG: Final[str] = "服务账号禁止发起或查询月度考核计算批次"
_SUPPORT_SESSION_RUN_FORBIDDEN_MSG: Final[str] = "排障会话禁止发起或操作月度考核计算批次"
_BOUND_OBJECT_TYPE_RUN_BATCH: Final[str] = "assessment_run_batch"
_TOTAL_PROGRESS_STEPS: Final[int] = 4
# 领取计算任务的 worker 心跳超过该秒数即视为已退出（Procrastinate 默认 10 秒一次心跳，留足余量防误判）
_RUN_WORKER_HEARTBEAT_STALE_SECONDS: Final[int] = 120
_RUN_INTERRUPTED_MSG: Final[str] = "计算任务已中断（租户维护、进程退出或任务异常终止），已自动标记失败，可重新发起计算"
_TENANT_ACCESS_ERROR_CODES: Final[frozenset[ErrorCode]] = frozenset(
    {ErrorCode.TENANT_MAINTENANCE, ErrorCode.TENANT_UNAVAILABLE}
)

_IN_PROGRESS_STATUSES: Final[tuple[str, ...]] = (
    AssessmentRunBatchStatus.QUEUED.value,
    AssessmentRunBatchStatus.FETCHING.value,
    AssessmentRunBatchStatus.VALIDATING.value,
    AssessmentRunBatchStatus.CALCULATING.value,
)

_DEFAULT_PROGRESS_BY_STATUS: Final[dict[str, tuple[int, str]]] = {
    AssessmentRunBatchStatus.QUEUED.value: (0, "已排队，等待开始取数"),
    AssessmentRunBatchStatus.FETCHING.value: (1, "正在从业务数据源取数并生成输入快照"),
    AssessmentRunBatchStatus.VALIDATING.value: (2, "正在执行输入数据五维校验与工号匹配"),
    AssessmentRunBatchStatus.CALCULATING.value: (3, "正在执行公式引擎计算"),
    AssessmentRunBatchStatus.SUCCEEDED.value: (4, "计算完成"),
    AssessmentRunBatchStatus.FAILED.value: (0, "计算失败"),
}


class AssessmentRunBusinessFailedError(RuntimeError):
    """月度考核正式计算在取数、输入校验或公式计算阶段因业务/数据问题终止（由任务包装层映射为不可自动重试）。"""


class _RunInitError(RuntimeError):
    """计算任务初始化阶段的受控中文失败原因（批次关联方案或公式版本缺失等）。"""


def _stage_failure_message(prefix: str, exc: BaseException) -> str:
    """阶段失败的受控中文原因：AppError 用其稳定中文 message，其余只带异常类型名，绝不拼接原始异常文本。"""
    if isinstance(exc, AppError):
        return exc.message
    return f"{prefix}：{type(exc).__name__}"


def _is_tenant_access_error(exc: BaseException) -> bool:
    """租户维护中或不可用：此时无法写租户库，原样上抛由任务声明重试，或由下次发起计算时回收批次。"""
    return isinstance(exc, AppError) and exc.code in _TENANT_ACCESS_ERROR_CODES


@dataclass(frozen=True, slots=True)
class ResolvedMemberEmployee:
    """计算期校验通过的本租户有效成员员工快照（固化计算时的姓名、工号与主部门）。"""

    employee_id: UUID
    account_id: UUID
    employee_no: str
    display_name: str
    primary_department_id: UUID
    primary_department_name: str


async def _rollback_sessions(*sessions: AsyncSession | None) -> None:
    for sess in sessions:
        if sess is not None and sess.in_transaction():
            with contextlib.suppress(Exception):
                await sess.rollback()


async def _build_run_scheme_visibility_clause(
    tenant_session: AsyncSession,
    ctx: TenantContext,
) -> ColumnElement[bool]:
    """构造 assessment:run:execute 的方案可见条件（部门域 scope_filter ∪ 对象级协作者授权，拒绝域排除）。"""
    scope_clause = scope_filter(
        ctx,
        ASSESSMENT_RUN_EXECUTE,
        domain_column=AssessmentScheme.department_id,
        owner_column=AssessmentScheme.owner_employee_id,
    )
    granted_ids = await list_granted_object_ids(
        tenant_session,
        ctx=ctx,
        object_type=ObjectGrantObjectType.ASSESSMENT_SCHEME,
        manage_permission=None,
    )
    clauses: list[ColumnElement[bool]] = [scope_clause]
    if granted_ids and has_permission_anywhere(ctx, ASSESSMENT_RUN_EXECUTE):
        grant_clause = AssessmentScheme.id.in_(tuple(granted_ids))
        denied = denied_domains(ctx, ASSESSMENT_RUN_EXECUTE)
        if denied:
            grant_clause = grant_clause & AssessmentScheme.department_id.notin_(tuple(denied))
        clauses.append(grant_clause)
    return or_(*clauses)


async def _assert_scheme_accessible_for_run(
    tenant_session: AsyncSession,
    ctx: TenantContext,
    scheme: AssessmentScheme,
) -> None:
    """核验调用人在该考核方案所属部门域或对象级协作者授权下持有 assessment:run:execute，否则返回 404 防存在性探测。"""
    in_domain = authorize_record(
        ctx,
        ASSESSMENT_RUN_EXECUTE,
        domain_id=scheme.department_id,
        owner_employee_id=scheme.owner_employee_id,
    )
    if in_domain:
        return
    raw_obj = await check_object_access(
        tenant_session,
        ctx=ctx,
        object_type=ObjectGrantObjectType.ASSESSMENT_SCHEME,
        object_id=scheme.id,
        owner_employee_id=scheme.owner_employee_id,
        manage_permission=None,
    )
    if (
        raw_obj.can_read
        and has_permission_anywhere(ctx, ASSESSMENT_RUN_EXECUTE)
        and not is_permission_denied_in_domain(ctx, ASSESSMENT_RUN_EXECUTE, domain_id=scheme.department_id)
    ):
        return
    raise AppError(ErrorCode.NOT_FOUND, _SCHEME_NOT_FOUND_MSG)


async def _find_published_formula_for_month(
    tenant_session: AsyncSession,
    *,
    scheme_id: UUID,
    assessment_month: str,
) -> AssessmentFormulaVersion | None:
    """按规格选取该方案生效月份不晚于计算月份的最新已发布公式版本。"""
    return (
        await tenant_session.execute(
            select(AssessmentFormulaVersion)
            .where(
                AssessmentFormulaVersion.scheme_id == scheme_id,
                AssessmentFormulaVersion.status == AssessmentFormulaVersionStatus.PUBLISHED.value,
                AssessmentFormulaVersion.effective_month <= assessment_month,
            )
            .order_by(
                AssessmentFormulaVersion.effective_month.desc(),
                AssessmentFormulaVersion.version_no.desc(),
            )
            .limit(1)
        )
    ).scalar_one_or_none()


def _parse_validation_issues(raw: object) -> list[InputValidationIssue]:
    if raw is None or raw == []:
        return []
    if not isinstance(raw, list):
        raise ValueError(f"计算批次 validation_issues JSONB 结构非法：期望数组，实际为 {type(raw).__name__}")
    return [InputValidationIssue.model_validate(item) for item in raw]


def _parse_stage_timings(raw: object) -> dict[str, int]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, int] = {}
    for k, v in raw.items():
        if isinstance(k, str) and isinstance(v, (int, float)) and not isinstance(v, bool):
            out[k] = max(0, int(v))
    return out


def _resolve_progress_fields(
    batch: AssessmentRunBatch,
) -> tuple[int, int, str | None]:
    default_cur, default_label = _DEFAULT_PROGRESS_BY_STATUS.get(batch.status, (0, None))
    if batch.status == AssessmentRunBatchStatus.SUCCEEDED.value:
        return _TOTAL_PROGRESS_STEPS, _TOTAL_PROGRESS_STEPS, "计算完成"
    if batch.status == AssessmentRunBatchStatus.FAILED.value:
        timings = batch.stage_timings_ms or {}
        completed_stages = sum(1 for k in ("fetching", "validating", "calculating") if k in timings)
        return completed_stages, _TOTAL_PROGRESS_STEPS, default_label
    return default_cur, _TOTAL_PROGRESS_STEPS, default_label


def _serialize_batch_item(
    batch: AssessmentRunBatch,
    *,
    scheme_code: str,
    scheme_name: str,
    formula_effective_month: str,
    formula_version_no: int,
    initiator_name: str,
) -> AssessmentRunBatchItem:
    issues = _parse_validation_issues(batch.validation_issues)
    progress_cur, progress_total, stage_label = _resolve_progress_fields(batch)
    return AssessmentRunBatchItem(
        id=batch.id,
        scheme_id=batch.scheme_id,
        scheme_code=scheme_code,
        scheme_name=scheme_name,
        assessment_month=batch.assessment_month,
        formula_version_id=batch.formula_version_id,
        formula_effective_month=formula_effective_month,
        formula_version_no=formula_version_no,
        status=AssessmentRunBatchStatus(batch.status),
        is_current=bool(batch.is_current),
        input_row_count=batch.input_row_count,
        input_snapshot_sha256=batch.input_snapshot_sha256,
        issue_count=len(issues),
        error_message=batch.error_message,
        stage_timings_ms=_parse_stage_timings(batch.stage_timings_ms),
        initiated_by_employee_id=batch.initiated_by_employee_id,
        initiator_name=initiator_name,
        task_business_op_id=batch.task_business_op_id,
        progress_current=progress_cur,
        progress_total=progress_total,
        stage_label=stage_label,
        started_at=batch.started_at,
        completed_at=batch.completed_at,
        created_at=batch.created_at,
        updated_at=batch.updated_at,
    )


def _serialize_batch_detail(
    batch: AssessmentRunBatch,
    *,
    scheme_code: str,
    scheme_name: str,
    formula_effective_month: str,
    formula_version_no: int,
    initiator_name: str,
) -> AssessmentRunBatchDetail:
    base = _serialize_batch_item(
        batch,
        scheme_code=scheme_code,
        scheme_name=scheme_name,
        formula_effective_month=formula_effective_month,
        formula_version_no=formula_version_no,
        initiator_name=initiator_name,
    )
    snapshot_model = AssessmentRunFetchConfigSnapshot.model_validate(batch.fetch_config_snapshot)
    issues = _parse_validation_issues(batch.validation_issues)
    return AssessmentRunBatchDetail(
        **base.model_dump(),
        fetch_config_snapshot=snapshot_model,
        input_snapshot_storage_key=batch.input_snapshot_storage_key,
        validation_issues=issues,
    )


# 不注册为 AI 工具：方案选项仅供计算批次页发起计算与筛选使用，受 assessment:run:execute 约束。
async def list_assessment_run_scheme_options(
    ctx: TenantContext,
    tenant_session: AsyncSession,
) -> AssessmentRunSchemeOptionsResponse:
    """列出当前调用人在 assessment:run:execute 授权范围内可见的考核方案选项及配置就绪提示。"""
    ctx.require_human_account_id(_SERVICE_ACCOUNT_RUN_FORBIDDEN_MSG)
    if ctx.is_support_session:
        raise AppError(ErrorCode.PERMISSION_DENIED, _SUPPORT_SESSION_RUN_FORBIDDEN_MSG)

    aligned_ctx = await align_read_grants_to_snapshot(ctx, tenant_session)
    visibility = await _build_run_scheme_visibility_clause(tenant_session, aligned_ctx)
    schemes = list(
        (
            await tenant_session.execute(
                select(AssessmentScheme)
                .where(visibility)
                .order_by(AssessmentScheme.status.asc(), AssessmentScheme.updated_at.desc(), AssessmentScheme.id.asc())
            )
        )
        .scalars()
        .all()
    )
    if not schemes:
        return AssessmentRunSchemeOptionsResponse(items=[])

    scheme_ids = tuple(s.id for s in schemes)
    published_rows = (
        await tenant_session.execute(
            select(
                AssessmentFormulaVersion.scheme_id,
                AssessmentFormulaVersion.effective_month,
                AssessmentFormulaVersion.version_no,
            )
            .where(
                AssessmentFormulaVersion.scheme_id.in_(scheme_ids),
                AssessmentFormulaVersion.status == AssessmentFormulaVersionStatus.PUBLISHED.value,
            )
            .order_by(
                AssessmentFormulaVersion.scheme_id.asc(),
                AssessmentFormulaVersion.effective_month.desc(),
                AssessmentFormulaVersion.version_no.desc(),
            )
        )
    ).all()
    latest_by_scheme: dict[UUID, tuple[str, int]] = {}
    for s_id, eff_month, ver_no in published_rows:
        if s_id not in latest_by_scheme:
            latest_by_scheme[s_id] = (str(eff_month), int(ver_no))

    items = [
        AssessmentRunSchemeOption(
            id=s.id,
            code=s.code,
            name=s.name,
            status=AssessmentSchemeStatus(s.status),
            fetch_configured=s.fetch_data_source_id is not None and bool(s.fetch_sql and s.fetch_sql.strip()),
            latest_published_effective_month=latest_by_scheme[s.id][0] if s.id in latest_by_scheme else None,
            latest_published_version_no=latest_by_scheme[s.id][1] if s.id in latest_by_scheme else None,
        )
        for s in schemes
    ]
    return AssessmentRunSchemeOptionsResponse(items=items)


# 不注册为 AI 工具：发起月度正式计算会触发外部只读业务库取数、落盘快照并产生正式计算批次，禁止由 AI 智能体触发。
async def _reclaim_interrupted_batch(
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    tenant_id: UUID,
    batch_row: AssessmentRunBatch,
    now: datetime,
) -> bool:
    """回收已中断的进行中批次：其队列作业已终态（含维护重试用尽、初始化前租户不可用）或领取它的 worker 心跳丢失。

    回收即在调用方事务内把批次标记失败、通知发起人与方案负责人并写审计，释放“同方案同月份仅一个进行中批次”占位；
    作业仍在排队或执行中返回 False。任务中心记录未进入终态时（worker 已丢失，或维护期间无法同步）同步标记失败。
    """
    abandoned = await is_platform_task_job_abandoned(
        platform_session,
        tenant_id=tenant_id,
        business_op_id=batch_row.task_business_op_id,
        task_name=ASSESSMENT_RUN_EXECUTE_TASK_NAME,
        heartbeat_stale_seconds=_RUN_WORKER_HEARTBEAT_STALE_SECONDS,
    )
    if not abandoned:
        return False

    await _mark_batch_failed_and_notify(
        tenant_session,
        tenant_id=tenant_id,
        batch_row=batch_row,
        failed_stage=batch_row.status,
        issues=[
            InputValidationIssue(
                dimension=ValidationDimension.SCHEMA,
                code="run_interrupted",
                column=None,
                message=_RUN_INTERRUPTED_MSG,
                affected_count=0,
            )
        ],
        error_summary=_RUN_INTERRUPTED_MSG,
        stage_timings_ms=None,
        now=now,
        platform_session=platform_session,
    )
    await mark_failed(
        platform_session,
        tenant_id=tenant_id,
        business_op_id=batch_row.task_business_op_id,
        error_message=_RUN_INTERRUPTED_MSG,
        retryable=False,
        stage_label="计算任务已中断",
        tenant_session=tenant_session,
        only_if_unfinished=True,
    )
    return True


async def launch_assessment_run(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    payload: LaunchAssessmentRunRequest,
    clock: UtcClock = utc_now,
) -> AssessmentRunBatchDetail:
    """发起月度考核正式计算批次：校验方案、取数配置、已发布公式与并发互斥，经租户发件箱投递异步任务。"""
    ctx.require_human_account_id(_SERVICE_ACCOUNT_RUN_FORBIDDEN_MSG)
    if ctx.is_support_session:
        raise AppError(ErrorCode.PERMISSION_DENIED, _SUPPORT_SESSION_RUN_FORBIDDEN_MSG)
    now = read_clock(clock)
    try:
        guard = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=ASSESSMENT_RUN_EXECUTE,
            clock=lambda: now,
        )
        fresh_ctx = guard.ctx
        actor_account_id = fresh_ctx.require_human_account_id(_SERVICE_ACCOUNT_RUN_FORBIDDEN_MSG)

        # 行锁考核方案，防止并发发起同方案同月份竞争或并发修改取数配置
        scheme = (
            await tenant_session.execute(
                select(AssessmentScheme)
                .where(AssessmentScheme.id == payload.scheme_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if scheme is None:
            raise AppError(ErrorCode.NOT_FOUND, _SCHEME_NOT_FOUND_MSG)
        await _assert_scheme_accessible_for_run(tenant_session, fresh_ctx, scheme)

        if scheme.status != AssessmentSchemeStatus.ACTIVE.value:
            raise AppError(
                ErrorCode.ASSESSMENT_STATE_CONFLICT,
                "考核方案已归档，无法发起月度正式计算",
                detail={"reason": "scheme_archived", "scheme_id": str(scheme.id)},
            )

        if scheme.fetch_data_source_id is None or scheme.fetch_sql is None or not scheme.fetch_sql.strip():
            raise AppError(
                ErrorCode.ASSESSMENT_STATE_CONFLICT,
                "该考核方案尚未保存取数配置，请先配置业务数据源与只读取数 SQL 后再发起计算",
                detail={"reason": "fetch_config_not_configured", "scheme_id": str(scheme.id)},
            )

        ds = (
            await tenant_session.execute(
                select(TenantDataSource).where(TenantDataSource.id == scheme.fetch_data_source_id)
            )
        ).scalar_one_or_none()
        if ds is None:
            raise AppError(
                ErrorCode.ASSESSMENT_STATE_CONFLICT,
                "该考核方案取数配置关联的业务数据源不存在，请重新配置后再发起计算",
                detail={"reason": "data_source_not_found", "scheme_id": str(scheme.id)},
            )
        if ds.status != DataSourceStatus.ENABLED.value:
            raise AppError(
                ErrorCode.ASSESSMENT_STATE_CONFLICT,
                f"取数数据源「{ds.name}」已停用，请先启用数据源或更换取数配置后再发起计算",
                detail={"reason": "data_source_disabled", "data_source_id": str(ds.id)},
            )

        formula_ver = await _find_published_formula_for_month(
            tenant_session,
            scheme_id=scheme.id,
            assessment_month=payload.assessment_month,
        )
        if formula_ver is None or formula_ver.formula_definition is None:
            raise AppError(
                ErrorCode.ASSESSMENT_STATE_CONFLICT,
                f"当前考核方案在 {payload.assessment_month} 及之前没有已发布的公式版本，无法发起正式计算",
                detail={
                    "reason": "no_published_formula",
                    "scheme_id": str(scheme.id),
                    "assessment_month": payload.assessment_month,
                },
            )

        existing_in_progress = (
            await tenant_session.execute(
                select(AssessmentRunBatch)
                .where(
                    AssessmentRunBatch.scheme_id == scheme.id,
                    AssessmentRunBatch.assessment_month == payload.assessment_month,
                    AssessmentRunBatch.status.in_(_IN_PROGRESS_STATUSES),
                )
                .with_for_update()
                .limit(1)
            )
        ).scalar_one_or_none()
        reclaimed = False
        if existing_in_progress is not None:
            reclaimed = await _reclaim_interrupted_batch(
                tenant_session,
                platform_session,
                tenant_id=fresh_ctx.tenant_id,
                batch_row=existing_in_progress,
                now=now,
            )
            if not reclaimed:
                raise AppError(
                    ErrorCode.ASSESSMENT_STATE_CONFLICT,
                    (
                        f"方案「{scheme.name}」在 {payload.assessment_month} 已有进行中的计算批次，"
                        "请等待当前批次完成后再试"
                    ),
                    detail={
                        "reason": "run_already_in_progress",
                        "existing_batch_id": str(existing_in_progress.id),
                        "existing_status": str(existing_in_progress.status),
                    },
                )

        cleaned_sql = scheme.fetch_sql.strip()
        fetch_snapshot = AssessmentRunFetchConfigSnapshot(
            data_source_id=ds.id,
            data_source_code=ds.code,
            data_source_name=ds.name,
            fetch_sql=cleaned_sql,
            fetch_sql_sha256=hashlib.sha256(cleaned_sql.encode("utf-8")).hexdigest(),
        )
        batch_id = uuid4()
        business_op_id = uuid4()
        batch = AssessmentRunBatch(
            id=batch_id,
            scheme_id=scheme.id,
            assessment_month=payload.assessment_month,
            formula_version_id=formula_ver.id,
            fetch_config_snapshot=fetch_snapshot.model_dump(mode="json"),
            initiated_by_employee_id=fresh_ctx.employee_id,
            task_business_op_id=business_op_id,
            status=AssessmentRunBatchStatus.QUEUED.value,
            stage_timings_ms={},
            validation_issues=[],
            error_message=None,
            is_current=False,
            created_at=now,
            updated_at=now,
        )
        tenant_session.add(batch)
        try:
            await tenant_session.flush()
        except IntegrityError as exc:
            orig_str = str(exc.orig or exc)
            if "uq_assessment_run_batches_one_in_progress" in orig_str:
                raise AppError(
                    ErrorCode.ASSESSMENT_STATE_CONFLICT,
                    (
                        f"方案「{scheme.name}」在 {payload.assessment_month} 已有进行中的计算批次，"
                        "请等待当前批次完成后再试"
                    ),
                    detail={"reason": "run_already_in_progress"},
                ) from None
            raise

        await enqueue_tenant_task(
            tenant_session,
            task=ASSESSMENT_RUN_EXECUTE_TASK_NAME,
            payload=AssessmentRunExecutePayload(
                payload_version=1,
                tenant_id=fresh_ctx.tenant_id,
                batch_id=batch.id,
                scheme_id=scheme.id,
                assessment_month=payload.assessment_month,
                initiator_account_id=actor_account_id,
                initiator_employee_id=fresh_ctx.employee_id,
            ),
            business_op_id=business_op_id,
            meta=TaskCenterMeta(
                kind=ASSESSMENT_RUN_EXECUTE_TASK_NAME,
                title=f"月度考核计算：{scheme.name}（{payload.assessment_month}）",
                initiator_account_id=actor_account_id,
                initiator_employee_id=fresh_ctx.employee_id,
                subject_type=_BOUND_OBJECT_TYPE_RUN_BATCH,
                subject_id=str(batch.id),
                progress_total=_TOTAL_PROGRESS_STEPS,
                stage_label="已排队，等待开始取数",
            ),
        )

        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.ASSESSMENT_RUN_BATCH_CREATED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=actor_account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type=_BOUND_OBJECT_TYPE_RUN_BATCH,
            target_id=batch.id,
            detail={
                "scheme_id": str(scheme.id),
                "assessment_month": payload.assessment_month,
                "formula_version_id": str(formula_ver.id),
                "formula_version_no": formula_ver.version_no,
                "task_business_op_id": str(business_op_id),
            },
        )

        initiator_name = (
            await tenant_session.execute(select(Employee.display_name).where(Employee.id == fresh_ctx.employee_id))
        ).scalar_one_or_none() or "当前成员"

        await tenant_session.refresh(batch)
        detail = _serialize_batch_detail(
            batch,
            scheme_code=scheme.code,
            scheme_name=scheme.name,
            formula_effective_month=formula_ver.effective_month,
            formula_version_no=formula_ver.version_no,
            initiator_name=str(initiator_name),
        )
        await tenant_session.commit()
        if reclaimed:
            # 回收中断批次时同步了任务中心失败状态与通知 SSE，租户事务提交后再提交平台事务
            await platform_session.commit()
        return detail
    except BaseException:
        await _rollback_sessions(tenant_session, platform_session)
        raise


# 不注册为 AI 工具：计算批次列表面向具备 assessment:run:execute 的计算发起/排障角色，不作为通用 AI 工具暴露。
async def list_assessment_runs(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    query: ListAssessmentRunsQuery,
) -> AssessmentRunBatchListResponse:
    """分页查询授权可见方案的月度考核计算批次列表（关联实时任务进度）。"""
    ctx.require_human_account_id(_SERVICE_ACCOUNT_RUN_FORBIDDEN_MSG)
    if ctx.is_support_session:
        raise AppError(ErrorCode.PERMISSION_DENIED, _SUPPORT_SESSION_RUN_FORBIDDEN_MSG)

    aligned_ctx = await align_read_grants_to_snapshot(ctx, tenant_session)
    page_size = clamp_page_size(query.page_size)
    visibility = await _build_run_scheme_visibility_clause(tenant_session, aligned_ctx)

    stmt = (
        select(
            AssessmentRunBatch,
            AssessmentScheme.code,
            AssessmentScheme.name,
            AssessmentFormulaVersion.effective_month,
            AssessmentFormulaVersion.version_no,
            Employee.display_name,
        )
        .join(AssessmentScheme, AssessmentScheme.id == AssessmentRunBatch.scheme_id)
        .join(AssessmentFormulaVersion, AssessmentFormulaVersion.id == AssessmentRunBatch.formula_version_id)
        .join(Employee, Employee.id == AssessmentRunBatch.initiated_by_employee_id)
        .where(visibility)
    )
    if query.scheme_id is not None:
        stmt = stmt.where(AssessmentRunBatch.scheme_id == query.scheme_id)
    if query.assessment_month is not None:
        stmt = stmt.where(AssessmentRunBatch.assessment_month == query.assessment_month)
    if query.status is not None:
        stmt = stmt.where(AssessmentRunBatch.status == query.status.value)

    total = int((await tenant_session.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one())
    rows = (
        await tenant_session.execute(
            stmt.order_by(AssessmentRunBatch.created_at.desc(), AssessmentRunBatch.id.desc())
            .limit(page_size)
            .offset((query.page - 1) * page_size)
        )
    ).all()

    items = [
        _serialize_batch_item(
            batch,
            scheme_code=str(scheme_code),
            scheme_name=str(scheme_name),
            formula_effective_month=str(formula_eff),
            formula_version_no=int(formula_ver_no),
            initiator_name=str(initiator_name),
        )
        for batch, scheme_code, scheme_name, formula_eff, formula_ver_no, initiator_name in rows
    ]
    return AssessmentRunBatchListResponse(items=items, total=total, page=query.page, page_size=page_size)


# 不注册为 AI 工具：计算批次详情包含取数 SQL 快照、物理存储键与原始校验工号清单，禁止向外部大模型外发。
async def get_assessment_run(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    *,
    batch_id: UUID,
) -> AssessmentRunBatchDetail:
    """查看单个计算批次详情（含阶段耗时、输入快照摘要与完整结构化校验问题清单）。"""
    ctx.require_human_account_id(_SERVICE_ACCOUNT_RUN_FORBIDDEN_MSG)
    if ctx.is_support_session:
        raise AppError(ErrorCode.PERMISSION_DENIED, _SUPPORT_SESSION_RUN_FORBIDDEN_MSG)

    aligned_ctx = await align_read_grants_to_snapshot(ctx, tenant_session)
    row = (
        await tenant_session.execute(
            select(
                AssessmentRunBatch,
                AssessmentScheme,
                AssessmentFormulaVersion.effective_month,
                AssessmentFormulaVersion.version_no,
                Employee.display_name,
            )
            .join(AssessmentScheme, AssessmentScheme.id == AssessmentRunBatch.scheme_id)
            .join(AssessmentFormulaVersion, AssessmentFormulaVersion.id == AssessmentRunBatch.formula_version_id)
            .join(Employee, Employee.id == AssessmentRunBatch.initiated_by_employee_id)
            .where(AssessmentRunBatch.id == batch_id)
        )
    ).one_or_none()
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, _BATCH_NOT_FOUND_MSG)

    batch, scheme, formula_eff, formula_ver_no, initiator_name = row
    try:
        await _assert_scheme_accessible_for_run(tenant_session, aligned_ctx, scheme)
    except AppError as exc:
        if exc.code is ErrorCode.NOT_FOUND:
            raise AppError(ErrorCode.NOT_FOUND, _BATCH_NOT_FOUND_MSG) from None
        raise

    return _serialize_batch_detail(
        batch,
        scheme_code=scheme.code,
        scheme_name=scheme.name,
        formula_effective_month=str(formula_eff),
        formula_version_no=int(formula_ver_no),
        initiator_name=str(initiator_name),
    )


# ===========================================================================
# 异步计算流水线执行体（取数 → Parquet 快照 → 五维校验 → 公式引擎计算 → 通知与审计）
# ===========================================================================


async def _update_run_task_progress_safe(
    platform_session_factory: async_sessionmaker[AsyncSession],
    *,
    tenant_id: UUID,
    business_op_id: UUID | None,
    progress_current: int,
    stage_label: str,
) -> None:
    if business_op_id is None:
        return
    try:
        async with platform_session_factory() as p_sess, p_sess.begin():
            await report_progress(
                p_sess,
                tenant_id=tenant_id,
                business_op_id=business_op_id,
                done=progress_current,
                total=_TOTAL_PROGRESS_STEPS,
                stage_label=stage_label,
                force=True,
            )
    except Exception:
        logger.warning("更新月度考核计算任务进度失败，不影响计算批次状态", exc_info=True)


async def _mark_run_task_failed_safe(
    platform_session_factory: async_sessionmaker[AsyncSession],
    *,
    tenant_id: UUID,
    business_op_id: UUID | None,
    error_message: str,
    stage_label: str,
) -> None:
    if business_op_id is None:
        return
    try:
        async with platform_session_factory() as p_sess, p_sess.begin():
            await mark_failed(
                p_sess,
                tenant_id=tenant_id,
                business_op_id=business_op_id,
                error_message=error_message[:500],
                retryable=False,
                stage_label=stage_label[:64],
                only_if_unfinished=True,
            )
    except Exception:
        logger.warning("更新月度考核计算任务中心失败状态时出错，计算批次已标记失败", exc_info=True)


def _extract_platform_engine(
    platform_session_factory: async_sessionmaker[AsyncSession],
) -> AsyncEngine | None:
    bind = platform_session_factory.kw.get("bind")
    return bind if isinstance(bind, AsyncEngine) else None


async def _load_active_member_employees_by_no(
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    tenant_id: UUID,
) -> dict[str, ResolvedMemberEmployee]:
    """查询本租户平台成员关系为 active 且具备员工工号的成员员工映射（工号 -> 员工与主部门快照）。"""
    active_account_ids = tuple(
        (
            await platform_session.execute(
                select(TenantMembership.account_id).where(
                    TenantMembership.tenant_id == tenant_id,
                    TenantMembership.status == TenantMembershipStatus.ACTIVE,
                )
            )
        )
        .scalars()
        .all()
    )
    if not active_account_ids:
        return {}

    emp_rows = (
        await tenant_session.execute(
            select(
                Employee.id,
                Employee.account_id,
                Employee.employee_no,
                Employee.display_name,
                Employee.primary_department_id,
                Department.name,
            )
            .join(Department, Department.id == Employee.primary_department_id)
            .where(
                Employee.employee_type == EmployeeType.MEMBER.value,
                Employee.account_id.in_(active_account_ids),
                Employee.employee_no.is_not(None),
                Employee.primary_department_id.is_not(None),
            )
        )
    ).all()
    mapping: dict[str, ResolvedMemberEmployee] = {}
    for emp_id, acc_id, emp_no, display_name, primary_dept_id, dept_name in emp_rows:
        clean_no = str(emp_no).strip()
        if clean_no and acc_id is not None and primary_dept_id is not None:
            mapping[clean_no] = ResolvedMemberEmployee(
                employee_id=emp_id,
                account_id=acc_id,
                employee_no=clean_no,
                display_name=str(display_name),
                primary_department_id=primary_dept_id,
                primary_department_name=str(dept_name),
            )
    return mapping


async def _load_previous_month_baseline(
    tenant_session: AsyncSession,
    *,
    scheme_id: UUID,
    assessment_month: str,
    formula: FormulaDefinition,
    tenant_id: UUID,
    storage_root: Path,
) -> MonthlyBaselineSummary | None:
    """加载上月（严格 M-1）最近一次成功计算批次的输入基线摘要，供环比人数与关键指标总量异常波动校验使用。

    上月没有成功批次时返回 None（不回退到更早月份），环比校验按无基线处理。
    """
    prev_batch = (
        await tenant_session.execute(
            select(AssessmentRunBatch)
            .where(
                AssessmentRunBatch.scheme_id == scheme_id,
                AssessmentRunBatch.assessment_month == shift_year_month(assessment_month, -1),
                AssessmentRunBatch.status == AssessmentRunBatchStatus.SUCCEEDED.value,
            )
            .order_by(
                AssessmentRunBatch.is_current.desc(),
                AssessmentRunBatch.completed_at.desc().nullslast(),
                AssessmentRunBatch.created_at.desc(),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if prev_batch is None:
        return None
    if prev_batch.input_baseline_summary is not None:
        return MonthlyBaselineSummary.model_validate(prev_batch.input_baseline_summary)
    if prev_batch.input_snapshot_file_id is not None and prev_batch.input_snapshot_sha256 is not None:
        prev_file = await files_service.get_stored_file_by_id(tenant_session, prev_batch.input_snapshot_file_id)
        if prev_file is not None:
            snapshot_bytes = await asyncio.to_thread(
                files_service.read_tenant_file_bytes,
                prev_file,
                tenant_id=tenant_id,
                storage_root=storage_root,
            )
            with tempfile.TemporaryDirectory(prefix="zghmvp-prev-baseline-") as tmp_dir:
                tmp_path = Path(tmp_dir) / "prev.parquet"
                tmp_path.write_bytes(snapshot_bytes)
                lazy_prev = verify_and_scan_parquet(tmp_path, expected_sha256=prev_batch.input_snapshot_sha256)
                return await asyncio.to_thread(build_baseline_summary, lazy_prev, formula)
    return None


def _write_dataframe_to_parquet_bytes(df: pl.DataFrame) -> tuple[bytes, str]:
    with tempfile.TemporaryDirectory(prefix="zghmvp-run-snap-") as tmp_dir:
        tmp_file = Path(tmp_dir) / "input_snapshot.parquet"
        artifact = write_parquet_snapshot(df, tmp_file)
        return Path(artifact.snapshot_path).read_bytes(), artifact.sha256


async def _resolve_failure_notification_recipients(
    tenant_session: AsyncSession,
    *,
    initiator_employee_id: UUID,
    scheme_owner_employee_id: UUID,
) -> list[EmployeeRecipient]:
    """解析失败通知收件人清单（发起人 + 方案负责人中仍为成员员工者，同一人由 notify() 自动去重）。"""
    ordered_ids = [initiator_employee_id, scheme_owner_employee_id]
    rows = (
        await tenant_session.execute(
            select(Employee.id, Employee.account_id).where(
                Employee.id.in_(ordered_ids),
                Employee.employee_type == EmployeeType.MEMBER.value,
                Employee.account_id.is_not(None),
            )
        )
    ).all()
    account_by_employee: dict[UUID, UUID] = {emp_id: acc_id for emp_id, acc_id in rows if acc_id is not None}
    return [
        EmployeeRecipient(employee_id=emp_id, account_id=account_by_employee[emp_id])
        for emp_id in ordered_ids
        if emp_id in account_by_employee
    ]


def _build_failure_summary(issues: Sequence[InputValidationIssue], fallback: str) -> str:
    if not issues:
        return fallback[:500]
    first = issues[0].message.strip()
    if len(issues) == 1:
        return first[:500]
    return f"共发现 {len(issues)} 项问题，首项：{first}"[:500]


async def _mark_batch_failed_and_notify(
    tenant_session: AsyncSession,
    *,
    tenant_id: UUID,
    batch_row: AssessmentRunBatch,
    failed_stage: str,
    issues: Sequence[InputValidationIssue],
    error_summary: str,
    stage_timings_ms: Mapping[str, int] | None,
    now: datetime,
    platform_session: AsyncSession | None = None,
    platform_engine: AsyncEngine | None = None,
) -> None:
    """在调用方租户事务内将进行中批次标记失败、落盘中文问题清单、通知发起人与方案负责人并写审计（不提交）。

    不触碰原当前生效批次；计算任务失败落库与发起计算时回收已中断批次共用本入口。
    """
    scheme = (
        await tenant_session.execute(select(AssessmentScheme).where(AssessmentScheme.id == batch_row.scheme_id))
    ).scalar_one()
    clean_summary = error_summary.strip()[:500] or "月度考核计算未通过，请查看问题清单"
    batch_row.status = AssessmentRunBatchStatus.FAILED.value
    batch_row.validation_issues = [issue.model_dump(mode="json") for issue in issues]
    batch_row.error_message = clean_summary
    if stage_timings_ms is not None:
        batch_row.stage_timings_ms = dict(stage_timings_ms)
    batch_row.completed_at = now
    batch_row.updated_at = now
    await tenant_session.flush()

    recipients = await _resolve_failure_notification_recipients(
        tenant_session,
        initiator_employee_id=batch_row.initiated_by_employee_id,
        scheme_owner_employee_id=scheme.owner_employee_id,
    )
    if recipients:
        await notify(
            tenant_session,
            recipients=recipients,
            template=TemplateCode.ASSESSMENT_RUN_FAILED,
            variables={
                "scheme_name": scheme.name[:120],
                "assessment_month": batch_row.assessment_month,
                "issue_count": len(issues),
                "error_summary": clean_summary,
            },
            dedupe_key=f"assessment_run_failed:{batch_row.id}",
            link=NotificationLink(
                target=LinkTarget.ASSESSMENT_RUNS_DETAIL,
                params={"batch_id": str(batch_row.id)},
            ),
            tenant_id=tenant_id,
            platform_session=platform_session,
            platform_engine=platform_engine,
            now=now,
        )

    await write_tenant_audit(
        tenant_session,
        action=TenantAuditAction.ASSESSMENT_RUN_BATCH_FAILED,
        actor_type=TenantAuditActorType.SYSTEM,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type=_BOUND_OBJECT_TYPE_RUN_BATCH,
        target_id=batch_row.id,
        detail={
            "scheme_id": str(batch_row.scheme_id),
            "assessment_month": batch_row.assessment_month,
            "formula_version_id": str(batch_row.formula_version_id),
            "failed_stage": failed_stage,
            "issue_count": len(issues),
        },
    )


async def _fail_batch_and_notify(
    *,
    platform_session_factory: async_sessionmaker[AsyncSession],
    payload: AssessmentRunExecutePayload,
    engine_pool: TenantEnginePool | None,
    business_op_id: UUID | None,
    failed_stage: str,
    stage_label: str,
    stage_timings_ms: dict[str, int],
    issues: Sequence[InputValidationIssue],
    error_summary: str,
    total_started: float,
    clock: UtcClock,
) -> None:
    """计算任务各阶段失败时另开租户会话将批次标记失败并通知，再同步任务中心失败状态。"""
    fail_now = read_clock(clock)
    timings = dict(stage_timings_ms)
    timings["total"] = max(0, int((time.perf_counter() - total_started) * 1000))
    clean_summary = error_summary.strip()[:500] or "月度考核计算未通过，请查看问题清单"

    async with (
        platform_session_factory() as p_fail,
        open_tenant_session(
            payload.tenant_id,
            platform_session=p_fail,
            engine_pool=engine_pool,
            now=fail_now,
        ) as t_fail,
    ):
        await p_fail.rollback()
        batch_row = (
            await t_fail.execute(
                select(AssessmentRunBatch).where(AssessmentRunBatch.id == payload.batch_id).with_for_update()
            )
        ).scalar_one_or_none()
        if batch_row is not None and batch_row.status in _IN_PROGRESS_STATUSES:
            await _mark_batch_failed_and_notify(
                t_fail,
                tenant_id=payload.tenant_id,
                batch_row=batch_row,
                failed_stage=failed_stage,
                issues=issues,
                error_summary=clean_summary,
                stage_timings_ms=timings,
                now=fail_now,
                platform_engine=_extract_platform_engine(platform_session_factory),
            )
            await t_fail.commit()

    await _mark_run_task_failed_safe(
        platform_session_factory,
        tenant_id=payload.tenant_id,
        business_op_id=business_op_id,
        error_message=clean_summary,
        stage_label=stage_label,
    )


def _compute_snapshotted_ranks_polars(
    run_result: AssessmentRunResult,
    *,
    formula: FormulaDefinition,
    active_employees_by_no: Mapping[str, ResolvedMemberEmployee],
) -> dict[str, tuple[int, int]]:
    """用 Polars 向量化表达式基于固化主部门重算全员排名与部门内排名（禁止 Python 逐行算分/排名）。"""
    if not run_result.records:
        return {}

    emp_nos: list[str] = []
    dept_ids: list[str] = []
    scores: list[float] = []
    for rec in run_result.records:
        member = active_employees_by_no.get(rec.employee_no)
        if member is None:
            raise RuntimeError(f"计算落库时未找到工号「{rec.employee_no}」对应的系统成员快照")
        emp_nos.append(rec.employee_no)
        dept_ids.append(str(member.primary_department_id))
        scores.append(float(rec.total_score))

    overall_rank_expr, dept_rank_expr = ranking_exprs(
        "total_score",
        department_col="department_id",
        method=formula.total_score.rank_method,
    )
    ranked_df = (
        pl.DataFrame(
            {
                "employee_no": emp_nos,
                "department_id": dept_ids,
                "total_score": scores,
            }
        )
        .with_columns(overall_rank_expr, dept_rank_expr)
        .select("employee_no", "overall_rank", "department_rank")
    )
    return {str(emp_no): (int(overall_r), int(dept_r)) for emp_no, overall_r, dept_r in ranked_df.iter_rows()}


def _build_result_insert_rows(
    *,
    batch_id: UUID,
    scheme_id: UUID,
    assessment_month: str,
    formula_version_id: UUID,
    formula: FormulaDefinition,
    run_result: AssessmentRunResult,
    active_employees_by_no: Mapping[str, ResolvedMemberEmployee],
    now: datetime,
) -> list[dict[str, Any]]:
    """组装逐员工考核结果行（固化主部门/姓名/工号与逐指标明细）。

    纯 CPU 计算，由调用方经 asyncio.to_thread 在写事务之外执行，避免大表结果拼装阻塞 worker 事件循环
    （阻塞会让同进程的 Procrastinate 心跳停摆，被误判为 worker 已退出）。
    """
    rank_by_emp_no = _compute_snapshotted_ranks_polars(
        run_result,
        formula=formula,
        active_employees_by_no=active_employees_by_no,
    )
    metric_def_by_code = {m.code: m for m in formula.metrics}

    insert_rows: list[dict[str, Any]] = []
    for rec in run_result.records:
        member = active_employees_by_no[rec.employee_no]
        overall_rank, dept_rank = rank_by_emp_no[rec.employee_no]
        metric_details: list[dict[str, Any]] = []
        for trace in rec.metrics:
            metric_def = metric_def_by_code.get(trace.metric_code)
            detail_entry: dict[str, Any] = {
                "metric_code": trace.metric_code,
                "metric_name": trace.metric_name,
                "raw_values": dict(trace.raw_values),
                "achievement_rate": trace.achievement_rate,
                "unclamped_score": trace.unclamped_score,
                "final_metric_score": trace.final_metric_score,
                "weight": trace.weight,
                "weighted_score": trace.weighted_score,
                "source_excerpt": metric_def.source_excerpt if metric_def is not None else None,
                "steps": [step.model_dump(mode="json") for step in metric_def.steps] if metric_def is not None else [],
            }
            metric_details.append(detail_entry)

        insert_rows.append(
            {
                "id": uuid4(),
                "batch_id": batch_id,
                "scheme_id": scheme_id,
                "assessment_month": assessment_month,
                "formula_version_id": formula_version_id,
                "employee_id": member.employee_id,
                "employee_no": member.employee_no,
                "employee_name": member.display_name,
                "department_id": member.primary_department_id,
                "department_name": member.primary_department_name,
                "total_score": Decimal(str(rec.total_score)),
                "rank": overall_rank,
                "department_rank": dept_rank,
                "metric_details": metric_details,
                "created_at": now,
            }
        )
    return insert_rows


async def _persist_calculation_results_and_activate_batch(
    tenant_session: AsyncSession,
    *,
    batch: AssessmentRunBatch,
    insert_rows: Sequence[dict[str, Any]],
    now: datetime,
) -> int:
    """落库已组装的逐员工考核结果，并在同一事务内原子切换当前生效批次。

    调用方须已按“方案 → 批次”的锁序锁住方案行与本批次，并核对本批次仍处于 calculating。
    不注册为 AI 工具：仅由异步月度考核计算任务在提交事务内调用。
    """
    # 先解除同方案同月份原当前生效批次（保留其历史结果与批次记录），释放唯一部分索引
    await tenant_session.execute(
        sa.update(AssessmentRunBatch)
        .where(
            AssessmentRunBatch.scheme_id == batch.scheme_id,
            AssessmentRunBatch.assessment_month == batch.assessment_month,
            AssessmentRunBatch.is_current.is_(True),
            AssessmentRunBatch.id != batch.id,
        )
        .values(is_current=False, updated_at=now)
    )
    await tenant_session.flush()

    if insert_rows:
        await tenant_session.execute(sa.insert(AssessmentResult), list(insert_rows))

    batch.status = AssessmentRunBatchStatus.SUCCEEDED.value
    batch.is_current = True
    batch.updated_at = now
    await tenant_session.flush()
    return len(insert_rows)


async def _lock_batch_owned_by_stage(
    tenant_session: AsyncSession,
    *,
    batch_id: UUID,
    expected_status: AssessmentRunBatchStatus,
) -> AssessmentRunBatch | None:
    """阶段提交围栏：行锁批次并核对它仍处于本任务推进到的阶段。

    批次已被发起计算时回收为失败（worker 曾被判定丢失但实际只是慢）或已到终态时返回 None，
    调用方必须回滚并直接结束任务：不写快照绑定、不写结果、不切换当前生效批次、不再上报进度。
    """
    batch = (
        await tenant_session.execute(
            select(AssessmentRunBatch)
            .where(AssessmentRunBatch.id == batch_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    if batch.status != expected_status.value:
        logger.warning(
            "月度考核计算批次已不再由本任务推进（可能已被回收），任务直接结束",
            extra={"batch_id": str(batch_id), "expected_status": expected_status.value, "status": batch.status},
        )
        return None
    return batch


# 不注册为 AI 工具：后台异步计算流水线由 Procrastinate worker 经租户发件箱触发，不向 AI 智能体开放。
async def execute_assessment_run_task(
    *,
    platform_session_factory: async_sessionmaker[AsyncSession],
    payload: AssessmentRunExecutePayload,
    storage_root: Path,
    secret_box: SecretBox,
    settings: Settings | None = None,
    platform_database_url: str | None = None,
    engine_pool: TenantEnginePool | None = None,
    business_op_id: UUID | None = None,
    clock: UtcClock = utc_now,
) -> bool:
    """Procrastinate 异步任务执行体：取数 -> Parquet 快照 -> 五维输入校验 -> 公式计算 -> (#214 落库接缝)。"""
    total_started = time.perf_counter()
    start_now = read_clock(clock)
    stage_timings_ms: dict[str, int] = {}

    # 1) 加载批次、方案与公式版本并切入 fetching 状态（初始化失败同样落库为失败并释放“进行中”占位）
    effective_op_id = business_op_id
    try:
        async with (
            platform_session_factory() as p_init,
            open_tenant_session(
                payload.tenant_id,
                platform_session=p_init,
                engine_pool=engine_pool,
                now=start_now,
            ) as t_init,
        ):
            await p_init.rollback()
            batch = (
                await t_init.execute(
                    select(AssessmentRunBatch)
                    .where(
                        AssessmentRunBatch.id == payload.batch_id,
                        AssessmentRunBatch.scheme_id == payload.scheme_id,
                    )
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if batch is None:
                raise AssessmentRunBusinessFailedError("目标计算批次不存在，任务中止")
            if batch.status in (AssessmentRunBatchStatus.SUCCEEDED.value, AssessmentRunBatchStatus.FAILED.value):
                return True
            effective_op_id = business_op_id or batch.task_business_op_id

            await ensure_tenant_config_loaded(payload.tenant_id, tenant_session=t_init)
            scheme = (
                await t_init.execute(select(AssessmentScheme).where(AssessmentScheme.id == batch.scheme_id))
            ).scalar_one_or_none()
            formula_ver = (
                await t_init.execute(
                    select(AssessmentFormulaVersion).where(AssessmentFormulaVersion.id == batch.formula_version_id)
                )
            ).scalar_one_or_none()
            if scheme is None or formula_ver is None or formula_ver.formula_definition is None:
                raise _RunInitError("计算批次关联的考核方案或已发布公式版本不存在，任务中止")

            scheme_code = scheme.code
            formula_version_id = formula_ver.id
            formula = FormulaDefinition.model_validate(formula_ver.formula_definition)
            fetch_snapshot = AssessmentRunFetchConfigSnapshot.model_validate(batch.fetch_config_snapshot)

            batch.status = AssessmentRunBatchStatus.FETCHING.value
            batch.started_at = start_now
            batch.updated_at = start_now
            await t_init.commit()
    except AssessmentRunBusinessFailedError:
        raise
    except Exception as exc:
        if _is_tenant_access_error(exc):
            raise
        logger.exception("月度考核计算任务初始化失败", extra={"batch_id": str(payload.batch_id)})
        msg = str(exc) if isinstance(exc, _RunInitError) else _stage_failure_message("计算任务初始化失败", exc)
        await _fail_batch_and_notify(
            platform_session_factory=platform_session_factory,
            payload=payload,
            engine_pool=engine_pool,
            business_op_id=effective_op_id,
            failed_stage="initializing",
            stage_label="计算任务初始化失败",
            stage_timings_ms=stage_timings_ms,
            issues=[
                InputValidationIssue(
                    dimension=ValidationDimension.SCHEMA,
                    code="init_failed",
                    column=None,
                    message=msg,
                    affected_count=0,
                )
            ],
            error_summary=msg,
            total_started=total_started,
            clock=clock,
        )
        raise AssessmentRunBusinessFailedError(msg) from None

    await _update_run_task_progress_safe(
        platform_session_factory,
        tenant_id=payload.tenant_id,
        business_op_id=effective_op_id,
        progress_current=1,
        stage_label="正在从业务数据源取数并生成输入快照",
    )

    # 2) Stage 1: 只读取数 + 落盘租户命名空间 Parquet 输入快照
    fetch_started = time.perf_counter()
    snapshot_path: Path
    snapshot_sha256: str
    input_row_count: int
    try:
        fetch_now = read_clock(clock)
        async with (
            platform_session_factory() as p_fetch,
            open_tenant_session(
                payload.tenant_id,
                platform_session=p_fetch,
                engine_pool=engine_pool,
                now=fetch_now,
            ) as t_fetch,
        ):
            fetched_df = await data_sources_service.execute_data_source_readonly_fetch_full_internal(
                t_fetch,
                tenant_id=payload.tenant_id,
                data_source_id=fetch_snapshot.data_source_id,
                fetch_sql=fetch_snapshot.fetch_sql,
                effective_month=payload.assessment_month,
                secret_box=secret_box,
                settings=settings,
                platform_database_url=platform_database_url,
            )
            parquet_bytes, parquet_sha256 = await asyncio.to_thread(_write_dataframe_to_parquet_bytes, fetched_df)
            batch_after_fetch = await _lock_batch_owned_by_stage(
                t_fetch,
                batch_id=payload.batch_id,
                expected_status=AssessmentRunBatchStatus.FETCHING,
            )
            if batch_after_fetch is None:
                await t_fetch.rollback()
                return True
            stored_file, snapshot_path = await files_service.store_generated(
                t_fetch,
                p_fetch,
                tenant_id=payload.tenant_id,
                category=FileCategory.BUSINESS_ATTACHMENT,
                owner_account_id=payload.initiator_account_id,
                owner_employee_id=payload.initiator_employee_id,
                filename=f"assessment_input_{scheme_code}_{payload.assessment_month}_{payload.batch_id.hex[:8]}.parquet",
                mime_type="application/vnd.apache.parquet",
                data=parquet_bytes,
                storage_root=storage_root,
                bound_object_type=_BOUND_OBJECT_TYPE_RUN_BATCH,
                bound_object_id=str(payload.batch_id),
                now=fetch_now,
            )
            if stored_file.sha256 != parquet_sha256:
                raise RuntimeError("输入快照文件落盘 SHA-256 校验不一致")

            snapshot_sha256 = stored_file.sha256
            input_row_count = fetched_df.height
            fetching_ms = max(0, int((time.perf_counter() - fetch_started) * 1000))
            stage_timings_ms["fetching"] = fetching_ms

            batch_after_fetch.input_snapshot_file_id = stored_file.id
            batch_after_fetch.input_snapshot_storage_key = stored_file.storage_key
            batch_after_fetch.input_snapshot_sha256 = snapshot_sha256
            batch_after_fetch.input_row_count = input_row_count
            batch_after_fetch.stage_timings_ms = dict(stage_timings_ms)
            batch_after_fetch.status = AssessmentRunBatchStatus.VALIDATING.value
            batch_after_fetch.updated_at = fetch_now
            await t_fetch.commit()
    except Exception as exc:
        if _is_tenant_access_error(exc):
            raise
        logger.exception("月度考核计算取数阶段失败", extra={"batch_id": str(payload.batch_id)})
        stage_timings_ms["fetching"] = max(0, int((time.perf_counter() - fetch_started) * 1000))
        msg = _stage_failure_message("取数或写入输入快照失败", exc)
        issue = InputValidationIssue(
            dimension=ValidationDimension.SCHEMA,
            code="fetch_failed",
            column=None,
            message=msg,
            affected_count=0,
        )
        await _fail_batch_and_notify(
            platform_session_factory=platform_session_factory,
            payload=payload,
            engine_pool=engine_pool,
            business_op_id=effective_op_id,
            failed_stage="fetching",
            stage_label="取数或快照生成失败",
            stage_timings_ms=stage_timings_ms,
            issues=[issue],
            error_summary=msg,
            total_started=total_started,
            clock=clock,
        )
        raise AssessmentRunBusinessFailedError(msg) from None

    await _update_run_task_progress_safe(
        platform_session_factory,
        tenant_id=payload.tenant_id,
        business_op_id=effective_op_id,
        progress_current=2,
        stage_label="正在执行输入数据五维校验与工号匹配",
    )

    # 3) Stage 2: 输入五维校验（结构/类型、范围/空值/有限性、重复工号、环比波动、工号匹配系统成员员工）
    validate_started = time.perf_counter()
    active_employees_by_no: dict[str, ResolvedMemberEmployee]
    baseline_dump: dict[str, Any] | None = None
    try:
        val_now = read_clock(clock)
        async with (
            platform_session_factory() as p_val,
            open_tenant_session(
                payload.tenant_id,
                platform_session=p_val,
                engine_pool=engine_pool,
                now=val_now,
            ) as t_val,
        ):
            previous_baseline = await _load_previous_month_baseline(
                t_val,
                scheme_id=payload.scheme_id,
                assessment_month=payload.assessment_month,
                formula=formula,
                tenant_id=payload.tenant_id,
                storage_root=storage_root,
            )
            active_employees_by_no = await _load_active_member_employees_by_no(
                t_val,
                p_val,
                tenant_id=payload.tenant_id,
            )
            await p_val.rollback()
            await t_val.rollback()

        def _run_validation_sync() -> tuple[bool, list[InputValidationIssue], MonthlyBaselineSummary | None]:
            lazy_input = verify_and_scan_parquet(snapshot_path, expected_sha256=snapshot_sha256)
            report = validate_assessment_input(
                lazy_input,
                formula,
                previous_baseline=previous_baseline,
                active_employee_nos=active_employees_by_no.keys(),
            )
            return report.ok, report.issues, report.summary

        validation_ok, validation_issues, summary = await asyncio.to_thread(_run_validation_sync)
        stage_timings_ms["validating"] = max(0, int((time.perf_counter() - validate_started) * 1000))

        if not validation_ok:
            summary_msg = _build_failure_summary(validation_issues, "输入数据校验未通过，已停止计算")
            await _fail_batch_and_notify(
                platform_session_factory=platform_session_factory,
                payload=payload,
                engine_pool=engine_pool,
                business_op_id=effective_op_id,
                failed_stage="validating",
                stage_label="输入数据校验未通过",
                stage_timings_ms=stage_timings_ms,
                issues=validation_issues,
                error_summary=summary_msg,
                total_started=total_started,
                clock=clock,
            )
            raise AssessmentRunBusinessFailedError(summary_msg)

        if summary is not None:
            baseline_dump = MonthlyBaselineSummary(
                effective_month=payload.assessment_month,
                headcount=summary.headcount,
                metric_sums=summary.metric_sums,
            ).model_dump(mode="json")

        calc_enter_now = read_clock(clock)
        async with (
            platform_session_factory() as p_calc_enter,
            open_tenant_session(
                payload.tenant_id,
                platform_session=p_calc_enter,
                engine_pool=engine_pool,
                now=calc_enter_now,
            ) as t_calc_enter,
        ):
            await p_calc_enter.rollback()
            batch_calc = await _lock_batch_owned_by_stage(
                t_calc_enter,
                batch_id=payload.batch_id,
                expected_status=AssessmentRunBatchStatus.VALIDATING,
            )
            if batch_calc is None:
                await t_calc_enter.rollback()
                return True
            batch_calc.status = AssessmentRunBatchStatus.CALCULATING.value
            batch_calc.input_baseline_summary = baseline_dump
            batch_calc.stage_timings_ms = dict(stage_timings_ms)
            batch_calc.updated_at = calc_enter_now
            await t_calc_enter.commit()
    except AssessmentRunBusinessFailedError:
        raise
    except Exception as exc:
        if _is_tenant_access_error(exc):
            raise
        logger.exception("月度考核计算输入校验阶段异常", extra={"batch_id": str(payload.batch_id)})
        stage_timings_ms["validating"] = max(0, int((time.perf_counter() - validate_started) * 1000))
        msg = _stage_failure_message("输入数据校验发生异常", exc)
        issue = InputValidationIssue(
            dimension=ValidationDimension.SCHEMA,
            code="validation_runtime_error",
            column=None,
            message=msg,
            affected_count=0,
        )
        await _fail_batch_and_notify(
            platform_session_factory=platform_session_factory,
            payload=payload,
            engine_pool=engine_pool,
            business_op_id=effective_op_id,
            failed_stage="validating",
            stage_label="输入校验异常",
            stage_timings_ms=stage_timings_ms,
            issues=[issue],
            error_summary=msg,
            total_started=total_started,
            clock=clock,
        )
        raise AssessmentRunBusinessFailedError(msg) from None

    await _update_run_task_progress_safe(
        platform_session_factory,
        tenant_id=payload.tenant_id,
        business_op_id=effective_op_id,
        progress_current=3,
        stage_label="正在执行公式引擎计算",
    )

    # 4) Stage 3: 公式引擎执行 + #214 落库接缝
    calc_started = time.perf_counter()
    try:
        run_result = await asyncio.to_thread(
            run_assessment,
            formula,
            snapshot_path,
            expected_sha256=snapshot_sha256,
        )
        stage_timings_ms["calculating"] = max(0, int((time.perf_counter() - calc_started) * 1000))
        total_ms = max(0, int((time.perf_counter() - total_started) * 1000))
        stage_timings_ms["total"] = total_ms

        done_now = read_clock(clock)
        insert_rows = await asyncio.to_thread(
            _build_result_insert_rows,
            batch_id=payload.batch_id,
            scheme_id=payload.scheme_id,
            assessment_month=payload.assessment_month,
            formula_version_id=formula_version_id,
            formula=formula,
            run_result=run_result,
            active_employees_by_no=active_employees_by_no,
            now=done_now,
        )
        async with (
            platform_session_factory() as p_done,
            open_tenant_session(
                payload.tenant_id,
                platform_session=p_done,
                engine_pool=engine_pool,
                now=done_now,
            ) as t_done,
        ):
            await p_done.rollback()
            # 锁序与发起计算一致（方案 → 批次）：与并发发起、回收互斥，切换当前生效批次期间不会被插队
            await t_done.execute(
                select(AssessmentScheme.id).where(AssessmentScheme.id == payload.scheme_id).with_for_update()
            )
            batch_done = await _lock_batch_owned_by_stage(
                t_done,
                batch_id=payload.batch_id,
                expected_status=AssessmentRunBatchStatus.CALCULATING,
            )
            if batch_done is None:
                await t_done.rollback()
                return True
            await _persist_calculation_results_and_activate_batch(
                t_done,
                batch=batch_done,
                insert_rows=insert_rows,
                now=done_now,
            )
            batch_done.status = AssessmentRunBatchStatus.SUCCEEDED.value
            batch_done.is_current = True
            batch_done.stage_timings_ms = dict(stage_timings_ms)
            batch_done.validation_issues = []
            batch_done.error_message = None
            batch_done.completed_at = done_now
            batch_done.updated_at = done_now
            await t_done.flush()

            await write_tenant_audit(
                t_done,
                action=TenantAuditAction.ASSESSMENT_RUN_BATCH_SUCCEEDED,
                actor_type=TenantAuditActorType.SYSTEM,
                outcome=TenantAuditOutcome.ALLOWED,
                target_type=_BOUND_OBJECT_TYPE_RUN_BATCH,
                target_id=payload.batch_id,
                detail={
                    "scheme_id": str(payload.scheme_id),
                    "assessment_month": payload.assessment_month,
                    "formula_version_id": str(formula_version_id),
                    "input_row_count": input_row_count,
                    "input_snapshot_sha256": snapshot_sha256,
                    "total_ms": total_ms,
                },
            )
            await t_done.commit()
    except Exception as exc:
        if _is_tenant_access_error(exc):
            raise
        # 原始异常可能含 SQL 参数或工号，只写日志，落库与通知只用受控中文原因 + 异常类型名
        logger.exception("月度考核计算公式计算或落库阶段失败", extra={"batch_id": str(payload.batch_id)})
        stage_timings_ms["calculating"] = max(0, int((time.perf_counter() - calc_started) * 1000))
        msg = _stage_failure_message("公式引擎计算或结果落库失败", exc)
        issue = InputValidationIssue(
            dimension=ValidationDimension.VALUE_BOUNDS,
            code="calculation_failed",
            column=None,
            message=msg[:500],
            affected_count=input_row_count,
        )
        await _fail_batch_and_notify(
            platform_session_factory=platform_session_factory,
            payload=payload,
            engine_pool=engine_pool,
            business_op_id=effective_op_id,
            failed_stage="calculating",
            stage_label="公式引擎计算失败",
            stage_timings_ms=stage_timings_ms,
            issues=[issue],
            error_summary=msg,
            total_started=total_started,
            clock=clock,
        )
        raise AssessmentRunBusinessFailedError(msg) from None

    await _update_run_task_progress_safe(
        platform_session_factory,
        tenant_id=payload.tenant_id,
        business_op_id=effective_op_id,
        progress_current=_TOTAL_PROGRESS_STEPS,
        stage_label="计算完成",
    )
    return True


__all__ = [
    "AssessmentRunBusinessFailedError",
    "ResolvedMemberEmployee",
    "execute_assessment_run_task",
    "get_assessment_run",
    "launch_assessment_run",
    "list_assessment_run_scheme_options",
    "list_assessment_runs",
]
