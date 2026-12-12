"""租户考核方案、公式版本、AI 提取、逐条确认、标准答案试算与发布治理服务层（v2 Pack 5）。

不注册为 AI 工具：本模块负责考核方案对象级授权、异步 AI 提取编排、人工确认门禁、试算与高危发布执行，
严禁绕过人工确认与双人审批向 AI 智能体开放直接写入。
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import tempfile
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any, Final, NoReturn, cast
from uuid import UUID, uuid4

import polars as pl
from pydantic import JsonValue, ValidationError
from sqlalchemy import Select, delete, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.gateway import InnerModelBuilder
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
from app.auth.object_access import (
    ObjectAccessResult,
    ObjectGrantSpec,
    check_object_access,
    list_granted_object_ids,
    list_object_grants,
    replace_object_grants,
)
from app.auth.permissions import (
    ASSESSMENT_FORMULA_EDIT,
    ASSESSMENT_FORMULA_PUBLISH_REQUEST,
    ASSESSMENT_SCHEME_MANAGE,
    ASSESSMENT_SCHEME_READ,
)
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
from app.core.settings import AppEnv, Settings
from app.db.tenant.assessments import (
    AssessmentFormulaMetricConfirmation,
    AssessmentFormulaVersion,
    AssessmentFormulaVersionStatus,
    AssessmentScheme,
    AssessmentSchemeStatus,
)
from app.db.tenant.data_sources import DataSourceStatus, TenantDataSource
from app.db.tenant.departments import Department
from app.db.tenant.employees import Employee, EmployeeType
from app.db.tenant.files import FileCategory, FileStatus, StoredFile
from app.db.tenant.object_grants import (
    ObjectGrantAccessLevel,
    ObjectGrantGranteeType,
    ObjectGrantObjectType,
)
from app.engine.analytics.readonly_pg import DuckDBSourceError
from app.engine.formulas.models import FormulaDefinition, InputColumnType
from app.engine.runner import AssessmentRunResult, run_assessment
from app.engine.sources import (
    FETCH_MONTH_PLACEHOLDER,
    validate_readonly_fetch_sql,
)
from app.engine.sources.snapshot import write_parquet_snapshot
from app.modules.ai import service as ai_service
from app.modules.approvals.schemas import ApprovalDetail
from app.modules.assessments.dashboard_service import (
    get_assessment_dashboard,
    list_assessment_dashboard_options,
)
from app.modules.assessments.diff import (
    build_deterministic_extraction_model,
    compute_definition_hash,
    compute_metric_hash,
    diff_formula_definitions,
    validate_extracted_formula,
)
from app.modules.assessments.document_parser import (
    SUPPORTED_SCHEME_DOCUMENT_EXTENSIONS,
    extract_document_text,
)
from app.modules.assessments.results_service import (
    ASSESSMENT_RESULT_EXPORT_DATA_SOURCE,
    ASSESSMENT_RESULT_EXPORT_SOURCE_KEY,
    ASSESSMENT_RESULT_EXPORT_TASK_KIND,
    AssessmentResultExportDataSource,
    build_assessment_result_filter_clause,
    create_assessment_result_export,
    download_assessment_result_export,
    explain_metric_calculation_steps,
    get_assessment_result_detail,
    get_assessment_result_export,
    list_assessment_result_options,
    list_assessment_results,
    load_scoped_assessment_result_detail,
    project_assessment_result_row,
    retry_assessment_result_export,
)
from app.modules.assessments.runs_service import (
    AssessmentRunBusinessFailedError,
    ResolvedMemberEmployee,
    execute_assessment_run_task,
    get_assessment_run,
    launch_assessment_run,
    list_assessment_run_scheme_options,
    list_assessment_runs,
)
from app.modules.assessments.schemas import (
    ASSESSMENT_EXTRACT_FORMULA_TASK_NAME,
    AssessmentCollaboratorItem,
    AssessmentCollaboratorsResponse,
    AssessmentExtractFormulaPayload,
    AssessmentFetchRequiredColumn,
    AssessmentFormulaVersionItem,
    AssessmentFormulaVersionListResponse,
    AssessmentSchemeFetchConfigResponse,
    AssessmentSchemeItem,
    AssessmentSchemeListResponse,
    ConfirmFormulaMetricsRequest,
    CreateAssessmentSchemeRequest,
    CreateFormulaRevisionRequest,
    CreateFormulaVersionRequest,
    FormulaDiffResponse,
    ListAssessmentSchemesQuery,
    MetricConfirmationItem,
    PreviewAssessmentFetchRequest,
    PreviewAssessmentFetchResponse,
    RequestFormulaPublishRequest,
    TrialRunEmployeeComparison,
    TrialRunFormulaRequest,
    TrialRunFormulaResponse,
    TrialRunMetricComparison,
    TriggerFormulaExtractionRequest,
    TriggerFormulaExtractionResponse,
    UpdateAssessmentCollaboratorsRequest,
    UpdateAssessmentSchemeFetchConfigRequest,
    UpdateAssessmentSchemeRequest,
    UpdateFormulaDraftRequest,
)
from app.modules.data_sources import service as data_sources_service
from app.modules.files import service as files_service
from app.tasks.dispatch import TaskCenterMeta, enqueue_tenant_task, report_progress
from app.tenancy import TenantEnginePool, open_tenant_session

logger = logging.getLogger(__name__)

_SCHEME_NOT_FOUND_MSG: Final[str] = "考核方案不存在"
_VERSION_NOT_FOUND_MSG: Final[str] = "考核公式版本不存在"
_IMMUTABLE_PUBLISHED_MSG: Final[str] = "已发布的考核公式版本已永久锁定，不可修改；请新建修订版本"
_PUBLISH_PREREQ_NOT_MET_MSG: Final[str] = "发布前须逐条确认全部指标并通过标准答案样本试算"
_SERVICE_ACCOUNT_WRITE_FORBIDDEN_MSG: Final[str] = "服务账号禁止修改考核方案、编辑考核公式或发起发布审批"
_BOUND_OBJECT_TYPE_FORMULA_VERSION: Final[str] = "assessment_formula_version"
_IMMUTABLE_STATUSES: Final[frozenset[str]] = frozenset(
    {
        AssessmentFormulaVersionStatus.PUBLISHED.value,
        AssessmentFormulaVersionStatus.SUPERSEDED.value,
    }
)


def _raise_field_error(loc: tuple[str | int, ...], code: str, message: str) -> NoReturn:
    raise AppError(
        ErrorCode.VALIDATION_FAILED,
        message,
        detail={"fields": [{"loc": list(loc), "code": code, "message": message}]},
    )


def _escape_like(raw: str) -> str:
    return raw.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


async def _rollback_sessions(*sessions: AsyncSession | None) -> None:
    for sess in sessions:
        if sess is not None and sess.in_transaction():
            with contextlib.suppress(Exception):
                await sess.rollback()


def _parse_formula_definition(raw: dict[str, Any] | None) -> FormulaDefinition | None:
    if raw is None:
        return None
    return FormulaDefinition.model_validate(raw)


def _compute_valid_confirmations(
    formula: FormulaDefinition | None,
    rows: Sequence[AssessmentFormulaMetricConfirmation],
) -> tuple[list[MetricConfirmationItem], list[str], bool]:
    """核对确认表记录与当前公式指标哈希是否一致，返回 (明细视图, 有效已确认编码列表, 是否全部确认)。"""
    if formula is None:
        return [], [], False
    expected_hashes = {m.code: compute_metric_hash(m) for m in formula.metrics}
    items: list[MetricConfirmationItem] = []
    valid_codes: list[str] = []
    for row in sorted(rows, key=lambda r: (r.metric_code, r.confirmed_at)):
        expected_hash = expected_hashes.get(row.metric_code)
        is_valid = expected_hash is not None and row.metric_hash == expected_hash
        if is_valid:
            valid_codes.append(row.metric_code)
        items.append(
            MetricConfirmationItem(
                metric_code=row.metric_code,
                metric_hash=row.metric_hash,
                confirmed_by_employee_id=row.confirmed_by_employee_id,
                confirmed_at=row.confirmed_at,
                is_valid=is_valid,
            )
        )
    all_confirmed = bool(expected_hashes) and set(expected_hashes.keys()).issubset(set(valid_codes))
    return items, sorted(set(valid_codes)), all_confirmed


async def _load_confirmations_map(
    tenant_session: AsyncSession,
    version_ids: Sequence[UUID],
) -> dict[UUID, list[AssessmentFormulaMetricConfirmation]]:
    if not version_ids:
        return {}
    rows = list(
        (
            await tenant_session.execute(
                select(AssessmentFormulaMetricConfirmation)
                .where(AssessmentFormulaMetricConfirmation.formula_version_id.in_(tuple(version_ids)))
                .order_by(AssessmentFormulaMetricConfirmation.metric_code.asc())
            )
        )
        .scalars()
        .all()
    )
    grouped: dict[UUID, list[AssessmentFormulaMetricConfirmation]] = {vid: [] for vid in version_ids}
    for row in rows:
        grouped.setdefault(row.formula_version_id, []).append(row)
    return grouped


def _serialize_scheme(scheme: AssessmentScheme, *, can_edit: bool) -> AssessmentSchemeItem:
    return AssessmentSchemeItem(
        id=scheme.id,
        code=scheme.code,
        name=scheme.name,
        description=scheme.description,
        department_id=scheme.department_id,
        owner_employee_id=scheme.owner_employee_id,
        default_data_source_id=scheme.default_data_source_id,
        status=AssessmentSchemeStatus(scheme.status),
        version=scheme.version,
        can_edit=can_edit,
        created_at=scheme.created_at,
        updated_at=scheme.updated_at,
    )


async def _load_publisher_names_map(
    platform_session: AsyncSession | None,
    *,
    tenant_id: UUID,
    versions: Sequence[AssessmentFormulaVersion],
) -> dict[UUID, str]:
    """批量解析公式版本对应已执行发布审批单的真实发布人（批准人）姓名。"""
    if platform_session is None:
        return {}
    approval_ids = [ver.published_approval_id for ver in versions if ver.published_approval_id is not None]
    if not approval_ids:
        return {}
    from app.modules.approvals import service as approvals_service

    approver_by_approval = await approvals_service.resolve_approval_approver_names(
        platform_session,
        tenant_id=tenant_id,
        approval_ids=approval_ids,
    )
    return {
        ver.id: approver_by_approval[ver.published_approval_id]
        for ver in versions
        if ver.published_approval_id is not None and ver.published_approval_id in approver_by_approval
    }


def _serialize_formula_version(
    ver: AssessmentFormulaVersion,
    confirmation_rows: Sequence[AssessmentFormulaMetricConfirmation],
    *,
    published_by_name: str | None = None,
) -> AssessmentFormulaVersionItem:
    parsed = _parse_formula_definition(ver.formula_definition)
    conf_items, valid_codes, all_confirmed = _compute_valid_confirmations(parsed, confirmation_rows)
    effective_trial_passed = (
        bool(ver.trial_passed)
        and ver.definition_hash is not None
        and ver.trial_passed_hash is not None
        and ver.trial_passed_hash == ver.definition_hash
    )
    raw_summary = cast(dict[str, JsonValue], dict(ver.trial_summary)) if isinstance(ver.trial_summary, dict) else None
    return AssessmentFormulaVersionItem(
        id=ver.id,
        scheme_id=ver.scheme_id,
        effective_month=ver.effective_month,
        version_no=ver.version_no,
        status=AssessmentFormulaVersionStatus(ver.status),
        source_file_id=ver.source_file_id,
        data_source_id=ver.data_source_id,
        formula_definition=parsed,
        definition_hash=ver.definition_hash,
        confirmed_metric_codes=valid_codes,
        metric_confirmations=conf_items,
        all_metrics_confirmed=all_confirmed,
        trial_passed=effective_trial_passed,
        trial_passed_hash=ver.trial_passed_hash,
        trial_summary=raw_summary,
        extraction_error=ver.extraction_error,
        published_at=ver.published_at,
        published_by_name=published_by_name,
        published_approval_id=ver.published_approval_id,
        pending_approval_id=ver.pending_approval_id,
        row_version=ver.row_version,
        created_by_employee_id=ver.created_by_employee_id,
        created_at=ver.created_at,
        updated_at=ver.updated_at,
    )


async def _check_scheme_access(
    tenant_session: AsyncSession,
    ctx: TenantContext,
    scheme: AssessmentScheme,
    *,
    permission_for_scope: str,
    require_edit: bool = False,
) -> ObjectAccessResult:
    """双重校验部门域数据范围与 assessment_scheme 对象级协作者授权。"""
    if ctx.is_support_session:
        in_scope = authorize_record(
            ctx,
            ASSESSMENT_SCHEME_READ,
            domain_id=scheme.department_id,
            owner_employee_id=scheme.owner_employee_id,
        )
        if not in_scope:
            raise AppError(ErrorCode.NOT_FOUND, _SCHEME_NOT_FOUND_MSG)
        if require_edit:
            raise AppError(ErrorCode.PERMISSION_DENIED, "排障会话仅允许只读查看，禁止修改考核方案或公式")
        return ObjectAccessResult(can_read=True, can_edit=False, is_owner=False, via_manage_permission=False)

    raw_obj = await check_object_access(
        tenant_session,
        ctx=ctx,
        object_type=ObjectGrantObjectType.ASSESSMENT_SCHEME,
        object_id=scheme.id,
        owner_employee_id=scheme.owner_employee_id,
        manage_permission=None,
    )
    in_manage_scope = authorize_record(
        ctx,
        ASSESSMENT_SCHEME_MANAGE,
        domain_id=scheme.department_id,
        owner_employee_id=scheme.owner_employee_id,
    )
    in_domain_scope = authorize_record(
        ctx,
        permission_for_scope,
        domain_id=scheme.department_id,
        owner_employee_id=scheme.owner_employee_id,
    )
    has_perm_not_denied = in_domain_scope or (
        has_permission_anywhere(ctx, permission_for_scope)
        and not is_permission_denied_in_domain(ctx, permission_for_scope, domain_id=scheme.department_id)
    )
    has_explicit_grant = raw_obj.can_read and not raw_obj.is_owner
    owner_in_scope = raw_obj.is_owner and in_domain_scope
    domain_managed = in_manage_scope and in_domain_scope
    explicit_grant_allowed = has_explicit_grant and has_perm_not_denied

    if not (domain_managed or owner_in_scope or explicit_grant_allowed):
        if require_edit and (raw_obj.is_owner or has_explicit_grant):
            can_read_scheme = authorize_record(
                ctx,
                ASSESSMENT_SCHEME_READ,
                domain_id=scheme.department_id,
                owner_employee_id=scheme.owner_employee_id,
            ) or (
                has_explicit_grant
                and has_permission_anywhere(ctx, ASSESSMENT_SCHEME_READ)
                and not is_permission_denied_in_domain(ctx, ASSESSMENT_SCHEME_READ, domain_id=scheme.department_id)
            )
            if can_read_scheme:
                raise AppError(ErrorCode.PERMISSION_DENIED, "当前账号在目标部门域缺少修改该考核方案或公式的权限")
        raise AppError(ErrorCode.NOT_FOUND, _SCHEME_NOT_FOUND_MSG)

    can_edit = domain_managed or owner_in_scope or (explicit_grant_allowed and raw_obj.can_edit)
    if require_edit and (not can_edit or not has_perm_not_denied):
        raise AppError(ErrorCode.PERMISSION_DENIED, "当前协作者仅具备只读权限，无权修改考核方案或公式")
    return ObjectAccessResult(
        can_read=True,
        can_edit=can_edit,
        is_owner=raw_obj.is_owner,
        via_manage_permission=domain_managed and not raw_obj.is_owner and not has_explicit_grant,
    )


async def _validate_department_exists(tenant_session: AsyncSession, department_id: UUID) -> Department:
    dept = (await tenant_session.execute(select(Department).where(Department.id == department_id))).scalar_one_or_none()
    if dept is None:
        _raise_field_error(("body", "department_id"), "department_not_found", "归属部门不存在")
    return dept


async def _validate_data_source_exists(
    tenant_session: AsyncSession,
    data_source_id: UUID | None,
) -> TenantDataSource | None:
    if data_source_id is None:
        return None
    ds = (
        await tenant_session.execute(select(TenantDataSource).where(TenantDataSource.id == data_source_id))
    ).scalar_one_or_none()
    if ds is None:
        _raise_field_error(("body", "data_source_id"), "data_source_not_found", "关联业务数据源不存在")
    if ds.status != DataSourceStatus.ENABLED.value:
        _raise_field_error(("body", "data_source_id"), "data_source_disabled", "关联业务数据源已停用，请先启用")
    return ds


async def _reconcile_pending_approval_if_ended(
    tenant_session: AsyncSession,
    platform_session: AsyncSession | None,
    ver: AssessmentFormulaVersion,
    *,
    now: datetime,
) -> None:
    """若公式版本处于 pending_approval 但对应审批单已过期/驳回/撤回/失败，则自动解锁回归草稿态。"""
    if ver.status != AssessmentFormulaVersionStatus.PENDING_APPROVAL.value or platform_session is None:
        return
    if ver.pending_approval_id is None:
        ver.status = AssessmentFormulaVersionStatus.PENDING_CONFIRMATION.value
        await tenant_session.flush()
        return

    from app.modules.approvals import service as approvals_service

    ended = await approvals_service.is_approval_ended(
        platform_session,
        approval_id=ver.pending_approval_id,
        now=now,
    )
    if not ended:
        return

    conf_map = await _load_confirmations_map(tenant_session, (ver.id,))
    parsed = _parse_formula_definition(ver.formula_definition)
    _items, valid_codes, all_confirmed = _compute_valid_confirmations(parsed, conf_map.get(ver.id, ()))
    ver.confirmed_metric_codes = valid_codes
    trial_ok = (
        bool(ver.trial_passed)
        and ver.definition_hash is not None
        and ver.trial_passed_hash == ver.definition_hash
        and all_confirmed
    )
    ver.status = (
        AssessmentFormulaVersionStatus.READY_FOR_APPROVAL.value
        if trial_ok
        else AssessmentFormulaVersionStatus.PENDING_CONFIRMATION.value
    )
    ver.pending_approval_id = None
    ver.updated_at = now
    await tenant_session.flush()


def _assert_version_mutable(ver: AssessmentFormulaVersion) -> None:
    """强制守护已发布/已被替代版本永久不可修改，以及审批中/提取中禁止直接编辑。"""
    if ver.status in _IMMUTABLE_STATUSES:
        raise AppError(
            ErrorCode.ASSESSMENT_STATE_CONFLICT,
            _IMMUTABLE_PUBLISHED_MSG,
            detail={"status": ver.status, "reason": "published_immutable"},
        )
    if ver.status == AssessmentFormulaVersionStatus.PENDING_APPROVAL.value:
        raise AppError(
            ErrorCode.ASSESSMENT_STATE_CONFLICT,
            "当前公式版本正在双人高危审批中，禁止修改；如需调整请先撤回审批申请",
            detail={"status": ver.status, "reason": "pending_approval"},
        )
    if ver.status == AssessmentFormulaVersionStatus.EXTRACTING.value:
        raise AppError(
            ErrorCode.ASSESSMENT_STATE_CONFLICT,
            "考核方案正在执行 AI 提取，请等待提取完成后再操作",
            detail={"status": ver.status, "reason": "extracting"},
        )


def _assert_row_version(ver: AssessmentFormulaVersion, expected_row_version: int) -> None:
    if ver.row_version != expected_row_version:
        raise AppError(
            ErrorCode.OBJECT_VERSION_CONFLICT,
            "考核公式版本已被他人更新，请刷新后重试",
            detail={"current_version": ver.row_version},
        )


# ===========================================================================
# 1. 考核方案管理与对象级协作者授权
# ===========================================================================


async def list_schemes(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    query: ListAssessmentSchemesQuery,
) -> AssessmentSchemeListResponse:
    """分页查询当前用户授权可见的考核方案列表（部门域 scope_filter + assessment_scheme 对象级授权）。"""
    aligned_ctx = await align_read_grants_to_snapshot(ctx, tenant_session)
    page_size = clamp_page_size(query.page_size)

    stmt: Select[AssessmentScheme] = select(AssessmentScheme)
    if aligned_ctx.is_support_session:
        stmt = stmt.where(
            scope_filter(
                aligned_ctx,
                ASSESSMENT_SCHEME_READ,
                domain_column=AssessmentScheme.department_id,
                owner_column=AssessmentScheme.owner_employee_id,
            )
        )
    else:
        granted_ids = await list_granted_object_ids(
            tenant_session,
            ctx=aligned_ctx,
            object_type=ObjectGrantObjectType.ASSESSMENT_SCHEME,
            manage_permission=None,
        )
        read_clause = scope_filter(
            aligned_ctx,
            ASSESSMENT_SCHEME_READ,
            domain_column=AssessmentScheme.department_id,
            owner_column=AssessmentScheme.owner_employee_id,
        )
        manage_clause = scope_filter(
            aligned_ctx,
            ASSESSMENT_SCHEME_MANAGE,
            domain_column=AssessmentScheme.department_id,
            owner_column=AssessmentScheme.owner_employee_id,
        )
        visibility_clauses = [
            manage_clause & read_clause,
            (AssessmentScheme.owner_employee_id == aligned_ctx.employee_id) & read_clause,
        ]
        if granted_ids and has_permission_anywhere(aligned_ctx, ASSESSMENT_SCHEME_READ):
            grant_clause = AssessmentScheme.id.in_(tuple(granted_ids))
            denied_read = denied_domains(aligned_ctx, ASSESSMENT_SCHEME_READ)
            if denied_read:
                grant_clause = grant_clause & AssessmentScheme.department_id.notin_(tuple(denied_read))
            visibility_clauses.append(grant_clause)
        stmt = stmt.where(or_(*visibility_clauses))

    if query.status is not None:
        stmt = stmt.where(AssessmentScheme.status == query.status.value)
    if query.department_id is not None:
        stmt = stmt.where(AssessmentScheme.department_id == query.department_id)
    if query.keyword is not None and query.keyword.strip():
        pat = f"%{_escape_like(query.keyword.strip())}%"
        stmt = stmt.where(
            or_(
                AssessmentScheme.code.ilike(pat, escape="\\"),
                AssessmentScheme.name.ilike(pat, escape="\\"),
            )
        )

    total = int((await tenant_session.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one())
    rows = list(
        (
            await tenant_session.execute(
                stmt.order_by(AssessmentScheme.updated_at.desc(), AssessmentScheme.id.asc())
                .limit(page_size)
                .offset((query.page - 1) * page_size)
            )
        )
        .scalars()
        .all()
    )

    items: list[AssessmentSchemeItem] = []
    for scheme in rows:
        if aligned_ctx.is_support_session:
            can_edit = False
        else:
            raw_access = await check_object_access(
                tenant_session,
                ctx=aligned_ctx,
                object_type=ObjectGrantObjectType.ASSESSMENT_SCHEME,
                object_id=scheme.id,
                owner_employee_id=scheme.owner_employee_id,
                manage_permission=None,
            )
            in_manage_scope = authorize_record(
                aligned_ctx,
                ASSESSMENT_SCHEME_MANAGE,
                domain_id=scheme.department_id,
                owner_employee_id=scheme.owner_employee_id,
            )
            in_read_scope = authorize_record(
                aligned_ctx,
                ASSESSMENT_SCHEME_READ,
                domain_id=scheme.department_id,
                owner_employee_id=scheme.owner_employee_id,
            )
            domain_managed = in_manage_scope and in_read_scope
            owner_in_scope = raw_access.is_owner and in_read_scope
            explicit_edit = (
                raw_access.can_edit
                and not raw_access.is_owner
                and not is_permission_denied_in_domain(
                    aligned_ctx,
                    ASSESSMENT_SCHEME_READ,
                    domain_id=scheme.department_id,
                )
            )
            can_edit = domain_managed or owner_in_scope or explicit_edit
        items.append(_serialize_scheme(scheme, can_edit=can_edit))

    return AssessmentSchemeListResponse(items=items, total=total, page=query.page, page_size=page_size)


async def get_scheme(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    *,
    scheme_id: UUID,
) -> AssessmentSchemeItem:
    """查询单个考核方案详情（越权或无对象级访问权一律返回 404）。"""
    aligned_ctx = await align_read_grants_to_snapshot(ctx, tenant_session)
    scheme = (
        await tenant_session.execute(select(AssessmentScheme).where(AssessmentScheme.id == scheme_id))
    ).scalar_one_or_none()
    if scheme is None:
        raise AppError(ErrorCode.NOT_FOUND, _SCHEME_NOT_FOUND_MSG)
    access = await _check_scheme_access(
        tenant_session,
        aligned_ctx,
        scheme,
        permission_for_scope=ASSESSMENT_SCHEME_READ,
        require_edit=False,
    )
    return _serialize_scheme(scheme, can_edit=access.can_edit)


async def create_scheme(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    payload: CreateAssessmentSchemeRequest,
    clock: UtcClock = utc_now,
) -> AssessmentSchemeItem:
    """新建租户考核方案（要求 assessment:scheme:manage 且目标部门在管理域内；禁止服务账号与排障会话）。"""
    ctx.require_human_account_id(_SERVICE_ACCOUNT_WRITE_FORBIDDEN_MSG)
    now = read_clock(clock)
    try:
        guard = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=ASSESSMENT_SCHEME_MANAGE,
            clock=lambda: now,
        )
        fresh_ctx = guard.ctx
        actor_account_id = fresh_ctx.require_human_account_id(_SERVICE_ACCOUNT_WRITE_FORBIDDEN_MSG)

        dept = await _validate_department_exists(tenant_session, payload.department_id)
        if not authorize_record(
            fresh_ctx,
            ASSESSMENT_SCHEME_MANAGE,
            domain_id=dept.id,
            owner_employee_id=fresh_ctx.employee_id,
        ):
            raise AppError(ErrorCode.PERMISSION_DENIED, "无权在该归属部门域下创建考核方案")

        await _validate_data_source_exists(tenant_session, payload.default_data_source_id)

        clean_name = payload.name.strip()
        if not clean_name:
            _raise_field_error(("body", "name"), "blank_name", "考核方案名称不能为空")
        clean_desc = payload.description.strip() if payload.description and payload.description.strip() else None

        existing_code = (
            await tenant_session.execute(select(AssessmentScheme.id).where(AssessmentScheme.code == payload.code))
        ).scalar_one_or_none()
        if existing_code is not None:
            _raise_field_error(("body", "code"), "duplicate_code", f"考核方案编码 {payload.code} 已存在")

        scheme = AssessmentScheme(
            id=uuid4(),
            code=payload.code,
            name=clean_name,
            description=clean_desc,
            department_id=dept.id,
            owner_employee_id=fresh_ctx.employee_id,
            default_data_source_id=payload.default_data_source_id,
            status=AssessmentSchemeStatus.ACTIVE.value,
            version=1,
            created_at=now,
            updated_at=now,
        )
        tenant_session.add(scheme)
        try:
            await tenant_session.flush()
        except IntegrityError:
            await tenant_session.rollback()
            _raise_field_error(("body", "code"), "duplicate_code", f"考核方案编码 {payload.code} 已存在")

        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.ASSESSMENT_SCHEME_CREATED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=actor_account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="assessment_scheme",
            target_id=scheme.id,
            detail={
                "code": scheme.code,
                "name": scheme.name,
                "department_id": str(scheme.department_id),
            },
        )
        await tenant_session.refresh(scheme)
        await tenant_session.commit()
        return _serialize_scheme(scheme, can_edit=True)
    except BaseException:
        await _rollback_sessions(tenant_session, platform_session)
        raise


async def update_scheme(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    scheme_id: UUID,
    payload: UpdateAssessmentSchemeRequest,
    clock: UtcClock = utc_now,
) -> AssessmentSchemeItem:
    """编辑考核方案元信息（乐观锁）。"""
    ctx.require_human_account_id(_SERVICE_ACCOUNT_WRITE_FORBIDDEN_MSG)
    now = read_clock(clock)
    try:
        guard = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=ASSESSMENT_SCHEME_MANAGE,
            clock=lambda: now,
        )
        fresh_ctx = guard.ctx
        actor_account_id = fresh_ctx.require_human_account_id(_SERVICE_ACCOUNT_WRITE_FORBIDDEN_MSG)

        scheme = (
            await tenant_session.execute(
                select(AssessmentScheme)
                .where(AssessmentScheme.id == scheme_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if scheme is None:
            raise AppError(ErrorCode.NOT_FOUND, _SCHEME_NOT_FOUND_MSG)

        await _check_scheme_access(
            tenant_session,
            fresh_ctx,
            scheme,
            permission_for_scope=ASSESSMENT_SCHEME_MANAGE,
            require_edit=True,
        )
        if scheme.version != payload.expected_version:
            raise AppError(
                ErrorCode.OBJECT_VERSION_CONFLICT,
                "考核方案已被他人修改，请刷新后重试",
                detail={"current_version": scheme.version},
            )

        if payload.name is not None:
            clean_name = payload.name.strip()
            if not clean_name:
                _raise_field_error(("body", "name"), "blank_name", "考核方案名称不能为空")
            scheme.name = clean_name
        if payload.description is not None:
            scheme.description = payload.description.strip() or None
        if payload.department_id is not None and payload.department_id != scheme.department_id:
            dept = await _validate_department_exists(tenant_session, payload.department_id)
            if not authorize_record(
                fresh_ctx,
                ASSESSMENT_SCHEME_MANAGE,
                domain_id=dept.id,
                owner_employee_id=fresh_ctx.employee_id,
            ):
                raise AppError(ErrorCode.PERMISSION_DENIED, "无权将考核方案变更至目标部门域")
            scheme.department_id = dept.id
        if payload.clear_default_data_source:
            scheme.default_data_source_id = None
        elif payload.default_data_source_id is not None:
            await _validate_data_source_exists(tenant_session, payload.default_data_source_id)
            scheme.default_data_source_id = payload.default_data_source_id
        if payload.status is not None:
            scheme.status = payload.status.value

        scheme.version += 1
        scheme.updated_at = now
        await tenant_session.flush()

        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.ASSESSMENT_SCHEME_UPDATED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=actor_account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="assessment_scheme",
            target_id=scheme.id,
            detail={
                "code": scheme.code,
                "name": scheme.name,
                "status": scheme.status,
            },
        )
        await tenant_session.refresh(scheme)
        await tenant_session.commit()
        return _serialize_scheme(scheme, can_edit=True)
    except BaseException:
        await _rollback_sessions(tenant_session, platform_session)
        raise


async def _serialize_collaborators(
    tenant_session: AsyncSession,
    *,
    scheme_id: UUID,
) -> list[AssessmentCollaboratorItem]:
    rows = await list_object_grants(
        tenant_session,
        object_type=ObjectGrantObjectType.ASSESSMENT_SCHEME,
        object_id=scheme_id,
    )
    if not rows:
        return []
    emp_ids = {r.grantee_id for r in rows if r.grantee_type == ObjectGrantGranteeType.EMPLOYEE.value}
    dept_ids = {r.grantee_id for r in rows if r.grantee_type == ObjectGrantGranteeType.DEPARTMENT.value}
    emp_names: dict[UUID, str] = {}
    if emp_ids:
        emp_names = dict(
            (
                await tenant_session.execute(
                    select(Employee.id, Employee.display_name).where(Employee.id.in_(tuple(emp_ids)))
                )
            ).all()
        )
    dept_names: dict[UUID, str] = {}
    if dept_ids:
        dept_names = dict(
            (
                await tenant_session.execute(
                    select(Department.id, Department.name).where(Department.id.in_(tuple(dept_ids)))
                )
            ).all()
        )
    return [
        AssessmentCollaboratorItem(
            id=r.id,
            grantee_type=ObjectGrantGranteeType(r.grantee_type),
            grantee_id=r.grantee_id,
            grantee_name=(
                emp_names.get(r.grantee_id, str(r.grantee_id))
                if r.grantee_type == ObjectGrantGranteeType.EMPLOYEE.value
                else dept_names.get(r.grantee_id, str(r.grantee_id))
            ),
            include_descendants=r.include_descendants,
            access_level=ObjectGrantAccessLevel(r.access_level),
            granted_by_employee_id=r.granted_by_employee_id,
            granted_at=r.granted_at,
        )
        for r in rows
    ]


async def get_scheme_collaborators(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    *,
    scheme_id: UUID,
) -> AssessmentCollaboratorsResponse:
    """查看考核方案对象级协作者列表。"""
    aligned_ctx = await align_read_grants_to_snapshot(ctx, tenant_session)
    scheme = (
        await tenant_session.execute(select(AssessmentScheme).where(AssessmentScheme.id == scheme_id))
    ).scalar_one_or_none()
    if scheme is None:
        raise AppError(ErrorCode.NOT_FOUND, _SCHEME_NOT_FOUND_MSG)
    await _check_scheme_access(
        tenant_session,
        aligned_ctx,
        scheme,
        permission_for_scope=ASSESSMENT_SCHEME_READ,
        require_edit=False,
    )
    grants = await _serialize_collaborators(tenant_session, scheme_id=scheme.id)
    return AssessmentCollaboratorsResponse(
        scheme_id=scheme.id,
        collaborators_version=scheme.collaborators_version,
        grants=grants,
    )


async def update_scheme_collaborators(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    scheme_id: UUID,
    payload: UpdateAssessmentCollaboratorsRequest,
    clock: UtcClock = utc_now,
) -> AssessmentCollaboratorsResponse:
    """更新考核方案对象级协作者授权（仅方案所有者或具备 assessment:scheme:manage 权限的管理者可操作）。"""
    ctx.require_human_account_id(_SERVICE_ACCOUNT_WRITE_FORBIDDEN_MSG)
    now = read_clock(clock)
    try:
        guard = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=ASSESSMENT_SCHEME_MANAGE,
            clock=lambda: now,
        )
        fresh_ctx = guard.ctx
        actor_account_id = fresh_ctx.require_human_account_id(_SERVICE_ACCOUNT_WRITE_FORBIDDEN_MSG)

        scheme = (
            await tenant_session.execute(
                select(AssessmentScheme)
                .where(AssessmentScheme.id == scheme_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if scheme is None:
            raise AppError(ErrorCode.NOT_FOUND, _SCHEME_NOT_FOUND_MSG)

        has_manage = authorize_record(
            fresh_ctx,
            ASSESSMENT_SCHEME_MANAGE,
            domain_id=scheme.department_id,
            owner_employee_id=scheme.owner_employee_id,
        )
        is_owner_allowed = scheme.owner_employee_id == fresh_ctx.employee_id and not is_permission_denied_in_domain(
            fresh_ctx,
            ASSESSMENT_SCHEME_MANAGE,
            domain_id=scheme.department_id,
        )
        if not is_owner_allowed and not has_manage:
            access = await check_object_access(
                tenant_session,
                ctx=fresh_ctx,
                object_type=ObjectGrantObjectType.ASSESSMENT_SCHEME,
                object_id=scheme.id,
                owner_employee_id=scheme.owner_employee_id,
                manage_permission=None,
            )
            if not access.can_read:
                raise AppError(ErrorCode.NOT_FOUND, _SCHEME_NOT_FOUND_MSG)
            raise AppError(ErrorCode.PERMISSION_DENIED, "仅考核方案创建人或具备方案管理权限的成员可配置协作者")
        if scheme.collaborators_version != payload.expected_collaborators_version:
            raise AppError(
                ErrorCode.OBJECT_VERSION_CONFLICT,
                "协作者清单已被他人修改，请刷新后重试",
                detail={"current_version": scheme.collaborators_version},
            )

        emp_ids = {g.grantee_id for g in payload.grants if g.grantee_type is ObjectGrantGranteeType.EMPLOYEE}
        dept_ids = {g.grantee_id for g in payload.grants if g.grantee_type is ObjectGrantGranteeType.DEPARTMENT}
        if emp_ids:
            found_emps = set(
                (
                    await tenant_session.execute(
                        select(Employee.id).where(
                            Employee.id.in_(tuple(emp_ids)),
                            Employee.employee_type == EmployeeType.MEMBER.value,
                        )
                    )
                )
                .scalars()
                .all()
            )
            if found_emps != emp_ids:
                _raise_field_error(("body", "grants"), "invalid_grantee", "包含不存在的员工协作者")
        if dept_ids:
            found_depts = set(
                (await tenant_session.execute(select(Department.id).where(Department.id.in_(tuple(dept_ids)))))
                .scalars()
                .all()
            )
            if found_depts != dept_ids:
                _raise_field_error(("body", "grants"), "invalid_grantee", "包含不存在的部门协作者")

        specs: Sequence[ObjectGrantSpec] = [
            ObjectGrantSpec(
                grantee_type=g.grantee_type,
                grantee_id=g.grantee_id,
                include_descendants=g.include_descendants,
                access_level=g.access_level,
            )
            for g in payload.grants
        ]
        saved = await replace_object_grants(
            tenant_session,
            object_type=ObjectGrantObjectType.ASSESSMENT_SCHEME,
            object_id=scheme.id,
            grants=specs,
            granted_by_employee_id=fresh_ctx.employee_id,
            now=now,
        )
        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.ASSESSMENT_SCHEME_COLLABORATORS_UPDATED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=actor_account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="assessment_scheme",
            target_id=scheme.id,
            detail={"code": scheme.code, "grant_count": len(saved)},
        )
        scheme.collaborators_version += 1
        collaborators_version = scheme.collaborators_version
        grants = await _serialize_collaborators(tenant_session, scheme_id=scheme.id)
        await tenant_session.commit()
        return AssessmentCollaboratorsResponse(
            scheme_id=scheme.id,
            collaborators_version=collaborators_version,
            grants=grants,
        )
    except BaseException:
        await _rollback_sessions(tenant_session, platform_session)
        raise


# ===========================================================================
# 1b. 方案级取数配置与只读取数预览（v2 #212）
# ===========================================================================


async def _find_applicable_published_formula_version(
    tenant_session: AsyncSession,
    *,
    scheme_id: UUID,
    effective_month: str | None = None,
) -> AssessmentFormulaVersion | None:
    """查找生效月份不晚于目标月份的最新已发布公式版本；若无则回退至该方案最新已发布版本。"""
    base_stmt = select(AssessmentFormulaVersion).where(
        AssessmentFormulaVersion.scheme_id == scheme_id,
        AssessmentFormulaVersion.status == AssessmentFormulaVersionStatus.PUBLISHED.value,
    )
    if effective_month is not None:
        matched = (
            await tenant_session.execute(
                base_stmt.where(AssessmentFormulaVersion.effective_month <= effective_month)
                .order_by(
                    AssessmentFormulaVersion.effective_month.desc(),
                    AssessmentFormulaVersion.version_no.desc(),
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if matched is not None:
            return matched

    return (
        await tenant_session.execute(
            base_stmt.order_by(
                AssessmentFormulaVersion.effective_month.desc(),
                AssessmentFormulaVersion.version_no.desc(),
            ).limit(1)
        )
    ).scalar_one_or_none()


def _extract_required_fetch_columns(
    formula_ver: AssessmentFormulaVersion | None,
) -> tuple[str, list[AssessmentFetchRequiredColumn]]:
    """提取取数宽表必须返回的工号列与已发布公式必填输入列清单。"""
    if formula_ver is None or formula_ver.formula_definition is None:
        return (
            "employee_no",
            [
                AssessmentFetchRequiredColumn(
                    column_name="employee_no",
                    label="员工工号",
                    data_type=InputColumnType.STRING.value,
                    is_key_column=True,
                )
            ],
        )

    formula = FormulaDefinition.model_validate(formula_ver.formula_definition)
    key_col = formula.validation.key_column
    spec_by_name = {spec.column_name: spec for spec in formula.inputs}

    required: list[AssessmentFetchRequiredColumn] = []
    key_spec = spec_by_name.get(key_col)
    required.append(
        AssessmentFetchRequiredColumn(
            column_name=key_col,
            label=key_spec.label if key_spec is not None else "员工工号",
            data_type=key_spec.data_type.value if key_spec is not None else InputColumnType.STRING.value,
            is_key_column=True,
        )
    )
    for spec in formula.inputs:
        if spec.column_name == key_col or not spec.required:
            continue
        required.append(
            AssessmentFetchRequiredColumn(
                column_name=spec.column_name,
                label=spec.label,
                data_type=spec.data_type.value,
                is_key_column=False,
            )
        )
    return key_col, required


async def _can_manage_and_edit_scheme(
    tenant_session: AsyncSession,
    ctx: TenantContext,
    scheme: AssessmentScheme,
) -> bool:
    """判断当前账号是否同时满足 assessment:scheme:manage 与该方案对象级编辑权。"""
    if ctx.is_support_session or ctx.account_id is None:
        return False
    if not has_permission_anywhere(ctx, ASSESSMENT_SCHEME_MANAGE):
        return False
    try:
        await _check_scheme_access(
            tenant_session,
            ctx,
            scheme,
            permission_for_scope=ASSESSMENT_SCHEME_MANAGE,
            require_edit=True,
        )
    except AppError:
        return False
    return True


async def _build_fetch_config_response(
    tenant_session: AsyncSession,
    scheme: AssessmentScheme,
    *,
    can_edit: bool,
) -> AssessmentSchemeFetchConfigResponse:
    effective_ds_id = scheme.fetch_data_source_id or scheme.default_data_source_id
    ds_code: str | None = None
    ds_name: str | None = None
    if effective_ds_id is not None:
        ds_row = (
            await tenant_session.execute(
                select(TenantDataSource.code, TenantDataSource.name).where(TenantDataSource.id == effective_ds_id)
            )
        ).one_or_none()
        if ds_row is not None:
            ds_code = str(ds_row[0])
            ds_name = str(ds_row[1])

    latest_published = await _find_applicable_published_formula_version(
        tenant_session,
        scheme_id=scheme.id,
        effective_month=None,
    )
    key_col, required_cols = _extract_required_fetch_columns(latest_published)

    return AssessmentSchemeFetchConfigResponse(
        scheme_id=scheme.id,
        configured=scheme.fetch_data_source_id is not None and scheme.fetch_sql is not None,
        data_source_id=scheme.fetch_data_source_id,
        effective_data_source_id=effective_ds_id,
        data_source_code=ds_code,
        data_source_name=ds_name,
        fetch_sql=scheme.fetch_sql,
        month_parameter_name=FETCH_MONTH_PLACEHOLDER,
        scheme_version=scheme.version,
        can_edit=can_edit,
        updated_at=scheme.fetch_config_updated_at,
        updated_by_employee_id=scheme.fetch_config_updated_by_employee_id,
        latest_published_formula_version_id=latest_published.id if latest_published is not None else None,
        latest_published_effective_month=latest_published.effective_month if latest_published is not None else None,
        latest_published_version_no=latest_published.version_no if latest_published is not None else None,
        key_column=key_col,
        required_columns=required_cols,
    )


# 不注册为 AI 工具：方案取数配置包含内部业务库表名与 SQL 逻辑，不在已签定只读 AI 工具清单内。
async def get_scheme_fetch_config(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    *,
    scheme_id: UUID,
) -> AssessmentSchemeFetchConfigResponse:
    """查询考核方案的取数配置、月份参数约定及最新已发布公式的必填列提示。"""
    aligned_ctx = await align_read_grants_to_snapshot(ctx, tenant_session)
    scheme = (
        await tenant_session.execute(select(AssessmentScheme).where(AssessmentScheme.id == scheme_id))
    ).scalar_one_or_none()
    if scheme is None:
        raise AppError(ErrorCode.NOT_FOUND, _SCHEME_NOT_FOUND_MSG)
    await _check_scheme_access(
        tenant_session,
        aligned_ctx,
        scheme,
        permission_for_scope=ASSESSMENT_SCHEME_READ,
        require_edit=False,
    )
    can_edit_fetch = await _can_manage_and_edit_scheme(tenant_session, aligned_ctx, scheme)
    return await _build_fetch_config_response(tenant_session, scheme, can_edit=can_edit_fetch)


# 不注册为 AI 工具：修改方案取数配置会影响月度正式计算的数据来源，仅允许人工管理员经权限与对象级编辑校验修改。
async def update_scheme_fetch_config(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    scheme_id: UUID,
    payload: UpdateAssessmentSchemeFetchConfigRequest,
    clock: UtcClock = utc_now,
) -> AssessmentSchemeFetchConfigResponse:
    """保存考核方案取数配置（要求 assessment:scheme:manage 与编辑权，乐观锁、只读 SQL 校验与审计）。"""
    ctx.require_human_account_id(_SERVICE_ACCOUNT_WRITE_FORBIDDEN_MSG)
    now = read_clock(clock)
    try:
        guard = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=ASSESSMENT_SCHEME_MANAGE,
            clock=lambda: now,
        )
        fresh_ctx = guard.ctx
        actor_account_id = fresh_ctx.require_human_account_id(_SERVICE_ACCOUNT_WRITE_FORBIDDEN_MSG)

        scheme = (
            await tenant_session.execute(
                select(AssessmentScheme)
                .where(AssessmentScheme.id == scheme_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if scheme is None:
            raise AppError(ErrorCode.NOT_FOUND, _SCHEME_NOT_FOUND_MSG)

        await _check_scheme_access(
            tenant_session,
            fresh_ctx,
            scheme,
            permission_for_scope=ASSESSMENT_SCHEME_MANAGE,
            require_edit=True,
        )
        if scheme.version != payload.expected_version:
            raise AppError(
                ErrorCode.OBJECT_VERSION_CONFLICT,
                "考核方案已被他人修改，请刷新后重试",
                detail={"current_version": scheme.version},
            )

        ds = await _validate_data_source_exists(tenant_session, payload.data_source_id)
        assert ds is not None

        cleaned_sql = payload.fetch_sql.strip()
        try:
            validate_readonly_fetch_sql(cleaned_sql)
        except DuckDBSourceError as exc:
            _raise_field_error(("body", "fetch_sql"), "invalid_readonly_sql", str(exc))

        sql_sha256 = hashlib.sha256(cleaned_sql.encode("utf-8")).hexdigest()
        scheme.fetch_data_source_id = ds.id
        scheme.fetch_sql = cleaned_sql
        scheme.fetch_config_updated_at = now
        scheme.fetch_config_updated_by_employee_id = fresh_ctx.employee_id
        scheme.version += 1
        scheme.updated_at = now
        await tenant_session.flush()

        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.ASSESSMENT_SCHEME_FETCH_CONFIG_UPDATED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=actor_account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="assessment_scheme",
            target_id=scheme.id,
            detail={
                "code": scheme.code,
                "data_source_id": str(ds.id),
                "data_source_code": ds.code,
                "fetch_sql_sha256": sql_sha256,
                "fetch_sql_length": len(cleaned_sql),
            },
        )
        await tenant_session.refresh(scheme)
        response = await _build_fetch_config_response(tenant_session, scheme, can_edit=True)
        await tenant_session.commit()
        return response
    except BaseException:
        await _rollback_sessions(tenant_session, platform_session)
        raise


# 不注册为 AI 工具：取数预览会解密外部业务数据源凭据并返回原始员工宽表数据，禁止向外部大模型外发或由 AI 智能体直接调用。
async def preview_scheme_fetch(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    *,
    scheme_id: UUID,
    payload: PreviewAssessmentFetchRequest,
    secret_box: SecretBox,
    settings: Settings,
) -> PreviewAssessmentFetchResponse:
    """按月份在沙箱中只读执行取数预览，限制行数与超时，并核验工号列及已发布公式全部必填输入列。"""
    ctx.require_human_account_id("服务账号禁止执行考核方案取数预览")
    if ctx.is_support_session:
        raise AppError(ErrorCode.PERMISSION_DENIED, "排障会话禁止连接外部业务库执行取数预览")

    aligned_ctx = await align_read_grants_to_snapshot(ctx, tenant_session)
    scheme = (
        await tenant_session.execute(select(AssessmentScheme).where(AssessmentScheme.id == scheme_id))
    ).scalar_one_or_none()
    if scheme is None:
        raise AppError(ErrorCode.NOT_FOUND, _SCHEME_NOT_FOUND_MSG)

    # 预览会连接业务库执行 SQL 并返回原始员工行数据（不经数据范围与字段策略），
    # 门槛与修改取数配置相同：方案管理权限 + 方案对象编辑权
    if not has_permission_anywhere(aligned_ctx, ASSESSMENT_SCHEME_MANAGE):
        raise AppError(ErrorCode.PERMISSION_DENIED, "仅具备方案管理与编辑权限的成员可执行取数预览")
    await _check_scheme_access(
        tenant_session,
        aligned_ctx,
        scheme,
        permission_for_scope=ASSESSMENT_SCHEME_MANAGE,
        require_edit=True,
    )

    effective_ds_id = payload.data_source_id if payload.data_source_id is not None else scheme.fetch_data_source_id
    effective_sql = payload.fetch_sql if payload.fetch_sql is not None else scheme.fetch_sql
    if effective_ds_id is None or effective_sql is None or not effective_sql.strip():
        msg = "当前考核方案尚未配置取数数据源与取数 SQL，请先配置后再执行预览"
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            msg,
            detail={
                "reason": "fetch_config_not_configured",
                "fields": [{"loc": ["body", "fetch_sql"], "code": "fetch_config_not_configured", "message": msg}],
            },
        )

    cleaned_sql = effective_sql.strip()
    try:
        validate_readonly_fetch_sql(cleaned_sql)
    except DuckDBSourceError as exc:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            str(exc),
            detail={
                "reason": "invalid_readonly_sql",
                "fields": [{"loc": ["body", "fetch_sql"], "code": "invalid_readonly_sql", "message": str(exc)}],
            },
        ) from None

    exec_result = await data_sources_service.execute_data_source_readonly_fetch_preview_internal(
        tenant_session,
        tenant_id=aligned_ctx.tenant_id,
        data_source_id=effective_ds_id,
        fetch_sql=cleaned_sql,
        effective_month=payload.effective_month,
        limit=payload.limit,
        timeout_seconds=float(payload.timeout_seconds),
        secret_box=secret_box,
        settings=settings,
    )

    matched_ver = await _find_applicable_published_formula_version(
        tenant_session,
        scheme_id=scheme.id,
        effective_month=payload.effective_month,
    )
    key_col, required_specs = _extract_required_fetch_columns(matched_ver)
    returned_col_names = [col.name for col in exec_result.columns]
    returned_col_set = set(returned_col_names)
    missing_specs = [spec for spec in required_specs if spec.column_name not in returned_col_set]

    if missing_specs:
        missing_key = key_col not in returned_col_set
        missing_names: list[JsonValue] = [spec.column_name for spec in missing_specs]
        returned_col_values: list[JsonValue] = list(returned_col_names)
        formatted_items = [
            (f"员工工号列「{spec.column_name}」" if spec.is_key_column else f"「{spec.label}（{spec.column_name}）」")
            for spec in missing_specs
        ]
        if matched_ver is None:
            msg = f"取数结果缺少{formatted_items[0]}，请在取数 SQL 中返回该列"
        else:
            msg = (
                f"取数结果缺少必填列（依据已发布公式 {matched_ver.effective_month} v{matched_ver.version_no}）："
                f"{'、'.join(formatted_items)}"
            )
        detail: dict[str, JsonValue] = {
            "reason": "missing_required_columns",
            "key_column": key_col,
            "missing_key_column": missing_key,
            "missing_columns": missing_names,
            "returned_columns": returned_col_values,
            "formula_version_id": str(matched_ver.id) if matched_ver is not None else None,
            "fields": [
                {
                    "loc": ["body", "fetch_sql"],
                    "code": "missing_required_columns",
                    "message": msg,
                }
            ],
        }
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            msg,
            detail=detail,
        )

    return PreviewAssessmentFetchResponse(
        scheme_id=scheme.id,
        data_source_id=effective_ds_id,
        effective_month=payload.effective_month,
        columns=exec_result.columns,
        rows=exec_result.rows,
        returned_row_count=exec_result.returned_row_count,
        limit=exec_result.limit,
        truncated=exec_result.truncated,
        elapsed_ms=exec_result.elapsed_ms,
        key_column=key_col,
        checked_formula_version_id=matched_ver.id if matched_ver is not None else None,
        checked_formula_effective_month=matched_ver.effective_month if matched_ver is not None else None,
        checked_formula_version_no=matched_ver.version_no if matched_ver is not None else None,
        required_columns=[spec.column_name for spec in required_specs],
    )


# ===========================================================================
# 2. 公式版本创建、查询、文档绑定与 Procrastinate AI 提取任务
# ===========================================================================


async def list_formula_versions(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    *,
    scheme_id: UUID,
    effective_month: str | None = None,
    platform_session: AsyncSession | None = None,
) -> AssessmentFormulaVersionListResponse:
    """列出指定考核方案下的公式版本清单（按生效月份降序、版本号降序）。"""
    aligned_ctx = await align_read_grants_to_snapshot(ctx, tenant_session)
    scheme = (
        await tenant_session.execute(select(AssessmentScheme).where(AssessmentScheme.id == scheme_id))
    ).scalar_one_or_none()
    if scheme is None:
        raise AppError(ErrorCode.NOT_FOUND, _SCHEME_NOT_FOUND_MSG)
    await _check_scheme_access(
        tenant_session,
        aligned_ctx,
        scheme,
        permission_for_scope=ASSESSMENT_SCHEME_READ,
        require_edit=False,
    )

    stmt = select(AssessmentFormulaVersion).where(AssessmentFormulaVersion.scheme_id == scheme.id)
    if effective_month is not None and effective_month.strip():
        stmt = stmt.where(AssessmentFormulaVersion.effective_month == effective_month.strip())
    rows = list(
        (
            await tenant_session.execute(
                stmt.order_by(
                    AssessmentFormulaVersion.effective_month.desc(),
                    AssessmentFormulaVersion.version_no.desc(),
                )
            )
        )
        .scalars()
        .all()
    )
    conf_map = await _load_confirmations_map(tenant_session, [r.id for r in rows])
    publisher_map = await _load_publisher_names_map(
        platform_session,
        tenant_id=aligned_ctx.tenant_id,
        versions=rows,
    )
    items = [
        _serialize_formula_version(
            r,
            conf_map.get(r.id, ()),
            published_by_name=publisher_map.get(r.id),
        )
        for r in rows
    ]
    return AssessmentFormulaVersionListResponse(scheme_id=scheme.id, items=items, total=len(items))


async def get_formula_version(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    *,
    scheme_id: UUID,
    version_id: UUID,
    platform_session: AsyncSession | None = None,
) -> AssessmentFormulaVersionItem:
    """查看单个考核公式版本详情（含逐条确认记录与试算摘要）。"""
    aligned_ctx = await align_read_grants_to_snapshot(ctx, tenant_session)
    scheme = (
        await tenant_session.execute(select(AssessmentScheme).where(AssessmentScheme.id == scheme_id))
    ).scalar_one_or_none()
    if scheme is None:
        raise AppError(ErrorCode.NOT_FOUND, _SCHEME_NOT_FOUND_MSG)
    await _check_scheme_access(
        tenant_session,
        aligned_ctx,
        scheme,
        permission_for_scope=ASSESSMENT_SCHEME_READ,
        require_edit=False,
    )
    ver = (
        await tenant_session.execute(
            select(AssessmentFormulaVersion).where(
                AssessmentFormulaVersion.id == version_id,
                AssessmentFormulaVersion.scheme_id == scheme.id,
            )
        )
    ).scalar_one_or_none()
    if ver is None:
        raise AppError(ErrorCode.NOT_FOUND, _VERSION_NOT_FOUND_MSG)
    conf_map = await _load_confirmations_map(tenant_session, (ver.id,))
    publisher_map = await _load_publisher_names_map(
        platform_session,
        tenant_id=aligned_ctx.tenant_id,
        versions=(ver,),
    )
    return _serialize_formula_version(
        ver,
        conf_map.get(ver.id, ()),
        published_by_name=publisher_map.get(ver.id),
    )


async def _prevalidate_staged_scheme_file(
    tenant_session: AsyncSession,
    *,
    source_file_id: UUID,
    owner_account_id: UUID,
) -> StoredFile:
    """在执行磁盘移动前先校验暂存文件归属、状态与扩展名，杜绝校验失败导致磁盘与数据库不一致。"""
    row = (
        await tenant_session.execute(
            select(StoredFile)
            .where(StoredFile.id == source_file_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if row is None or row.owner_account_id != owner_account_id or row.status != FileStatus.STAGED.value:
        raise AppError(ErrorCode.NOT_FOUND, "指定的暂存文件不存在或不可绑定")
    if row.extension.lower() not in SUPPORTED_SCHEME_DOCUMENT_EXTENSIONS:
        supported = "、".join(sorted(SUPPORTED_SCHEME_DOCUMENT_EXTENSIONS))
        _raise_field_error(
            ("body", "source_file_id"),
            "unsupported_document_extension",
            f"不支持的考核方案文档格式 .{row.extension}，当前支持：{supported}",
        )
    return row


async def _bind_scheme_source_file(
    tenant_session: AsyncSession,
    *,
    source_file_id: UUID,
    owner_account_id: UUID,
    formula_version_id: UUID,
    tenant_id: UUID,
    storage_root: Path,
    now: datetime,
) -> UUID:
    """先校验暂存文件状态与扩展名，再将文件绑定并移动至业务附件目录（staged -> bound）。"""
    await _prevalidate_staged_scheme_file(
        tenant_session,
        source_file_id=source_file_id,
        owner_account_id=owner_account_id,
    )
    bound_list = await files_service.bind_files(
        tenant_session,
        file_ids=[source_file_id],
        owner_account_id=owner_account_id,
        object_type=_BOUND_OBJECT_TYPE_FORMULA_VERSION,
        object_id=str(formula_version_id),
        target_category=FileCategory.BUSINESS_ATTACHMENT,
        tenant_id=tenant_id,
        storage_root=storage_root,
        now=now,
    )
    return bound_list[0].id


async def create_formula_version(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    scheme_id: UUID,
    payload: CreateFormulaVersionRequest,
    storage_root: Path,
    clock: UtcClock = utc_now,
) -> AssessmentFormulaVersionItem:
    """在指定考核方案与生效月份下新建公式版本（自动分配 version_no，可选绑定方案文档或初始公式定义）。"""
    ctx.require_human_account_id(_SERVICE_ACCOUNT_WRITE_FORBIDDEN_MSG)
    now = read_clock(clock)
    try:
        guard = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=ASSESSMENT_FORMULA_EDIT,
            clock=lambda: now,
        )
        fresh_ctx = guard.ctx
        actor_account_id = fresh_ctx.require_human_account_id(_SERVICE_ACCOUNT_WRITE_FORBIDDEN_MSG)

        scheme = (
            await tenant_session.execute(
                select(AssessmentScheme)
                .where(AssessmentScheme.id == scheme_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if scheme is None:
            raise AppError(ErrorCode.NOT_FOUND, _SCHEME_NOT_FOUND_MSG)
        await _check_scheme_access(
            tenant_session,
            fresh_ctx,
            scheme,
            permission_for_scope=ASSESSMENT_FORMULA_EDIT,
            require_edit=True,
        )
        if scheme.status != AssessmentSchemeStatus.ACTIVE.value:
            raise AppError(ErrorCode.ASSESSMENT_STATE_CONFLICT, "考核方案已归档，无法新建公式版本")

        effective_ds_id = (
            payload.data_source_id if payload.data_source_id is not None else scheme.default_data_source_id
        )
        await _validate_data_source_exists(tenant_session, effective_ds_id)

        max_ver = await tenant_session.scalar(
            select(func.max(AssessmentFormulaVersion.version_no)).where(
                AssessmentFormulaVersion.scheme_id == scheme.id,
                AssessmentFormulaVersion.effective_month == payload.effective_month,
            )
        )
        next_ver_no = int(max_ver or 0) + 1
        version_id = uuid4()

        formula_dict: dict[str, Any] | None = None
        def_hash: str | None = None
        initial_status = AssessmentFormulaVersionStatus.DRAFT.value
        if payload.formula_definition is not None:
            try:
                aligned = payload.formula_definition.model_copy(
                    update={
                        "formula_code": scheme.code.replace("-", "_"),
                        "version": next_ver_no,
                        "effective_month": payload.effective_month,
                    }
                )
                aligned = FormulaDefinition.model_validate(aligned.model_dump(mode="python"))
            except ValidationError as exc:
                first_msg = exc.errors()[0].get("msg", "公式结构校验未通过") if exc.errors() else "公式结构校验未通过"
                _raise_field_error(
                    ("body", "formula_definition"),
                    "invalid_formula_definition",
                    f"考核公式定义校验未通过：{first_msg}",
                )
            formula_dict = aligned.model_dump(mode="json")
            def_hash = compute_definition_hash(aligned)
            initial_status = AssessmentFormulaVersionStatus.PENDING_CONFIRMATION.value

        if payload.source_file_id is not None:
            await _prevalidate_staged_scheme_file(
                tenant_session,
                source_file_id=payload.source_file_id,
                owner_account_id=actor_account_id,
            )

        ver = AssessmentFormulaVersion(
            id=version_id,
            scheme_id=scheme.id,
            effective_month=payload.effective_month,
            version_no=next_ver_no,
            status=initial_status,
            source_file_id=payload.source_file_id,
            data_source_id=effective_ds_id,
            formula_definition=formula_dict,
            definition_hash=def_hash,
            confirmed_metric_codes=[],
            trial_passed=False,
            trial_passed_hash=None,
            trial_summary=None,
            extraction_error=None,
            row_version=1,
            created_by_employee_id=fresh_ctx.employee_id,
            created_at=now,
            updated_at=now,
        )
        tenant_session.add(ver)
        await tenant_session.flush()

        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.ASSESSMENT_FORMULA_CREATED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=actor_account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="assessment_formula_version",
            target_id=ver.id,
            detail={
                "scheme_id": str(scheme.id),
                "effective_month": ver.effective_month,
                "version_no": ver.version_no,
                "has_source_file": payload.source_file_id is not None,
            },
        )
        await tenant_session.flush()

        # 所有业务与数据库校验通过后再执行磁盘文件移动，避免回滚造成磁盘与库状态失步
        if payload.source_file_id is not None:
            await _bind_scheme_source_file(
                tenant_session,
                source_file_id=payload.source_file_id,
                owner_account_id=actor_account_id,
                formula_version_id=version_id,
                tenant_id=fresh_ctx.tenant_id,
                storage_root=storage_root,
                now=now,
            )

        await tenant_session.refresh(ver)
        await tenant_session.commit()
        return _serialize_formula_version(ver, ())
    except BaseException:
        await _rollback_sessions(tenant_session, platform_session)
        raise


async def trigger_formula_extraction(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    scheme_id: UUID,
    version_id: UUID,
    payload: TriggerFormulaExtractionRequest,
    storage_root: Path,
    clock: UtcClock = utc_now,
) -> TriggerFormulaExtractionResponse:
    """绑定方案文档并经租户发件箱投递 Procrastinate 异步任务 assessments.extract_formula。"""
    ctx.require_human_account_id(_SERVICE_ACCOUNT_WRITE_FORBIDDEN_MSG)
    now = read_clock(clock)
    try:
        guard = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=ASSESSMENT_FORMULA_EDIT,
            clock=lambda: now,
        )
        fresh_ctx = guard.ctx
        actor_account_id = fresh_ctx.require_human_account_id(_SERVICE_ACCOUNT_WRITE_FORBIDDEN_MSG)

        scheme = (
            await tenant_session.execute(select(AssessmentScheme).where(AssessmentScheme.id == scheme_id))
        ).scalar_one_or_none()
        if scheme is None:
            raise AppError(ErrorCode.NOT_FOUND, _SCHEME_NOT_FOUND_MSG)
        await _check_scheme_access(
            tenant_session,
            fresh_ctx,
            scheme,
            permission_for_scope=ASSESSMENT_FORMULA_EDIT,
            require_edit=True,
        )

        ver = (
            await tenant_session.execute(
                select(AssessmentFormulaVersion)
                .where(
                    AssessmentFormulaVersion.id == version_id,
                    AssessmentFormulaVersion.scheme_id == scheme.id,
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if ver is None:
            raise AppError(ErrorCode.NOT_FOUND, _VERSION_NOT_FOUND_MSG)

        await _reconcile_pending_approval_if_ended(tenant_session, platform_session, ver, now=now)
        _assert_version_mutable(ver)
        _assert_row_version(ver, payload.expected_row_version)

        if payload.data_source_id is not None:
            await _validate_data_source_exists(tenant_session, payload.data_source_id)
            ver.data_source_id = payload.data_source_id

        old_source_file_id = ver.source_file_id
        replacing_source_file = payload.source_file_id is not None and payload.source_file_id != old_source_file_id
        if replacing_source_file and payload.source_file_id is not None:
            await _prevalidate_staged_scheme_file(
                tenant_session,
                source_file_id=payload.source_file_id,
                owner_account_id=actor_account_id,
            )

        effective_source_file_id = payload.source_file_id if replacing_source_file else old_source_file_id
        if effective_source_file_id is None:
            _raise_field_error(("body", "source_file_id"), "missing_source_file", "触发 AI 提取前请先绑定考核方案文档")

        business_op_id = uuid4()
        ver.source_file_id = effective_source_file_id
        ver.status = AssessmentFormulaVersionStatus.EXTRACTING.value
        ver.extraction_error = None
        ver.row_version += 1
        ver.updated_at = now
        await tenant_session.flush()

        await enqueue_tenant_task(
            tenant_session,
            task=ASSESSMENT_EXTRACT_FORMULA_TASK_NAME,
            payload=AssessmentExtractFormulaPayload(
                payload_version=1,
                tenant_id=fresh_ctx.tenant_id,
                formula_version_id=ver.id,
                scheme_id=scheme.id,
                initiator_account_id=actor_account_id,
                initiator_employee_id=fresh_ctx.employee_id,
            ),
            business_op_id=business_op_id,
            meta=TaskCenterMeta(
                kind=ASSESSMENT_EXTRACT_FORMULA_TASK_NAME,
                title=f"考核方案 AI 提取：{scheme.name}（{ver.effective_month} v{ver.version_no}）",
                initiator_account_id=actor_account_id,
                initiator_employee_id=fresh_ctx.employee_id,
                subject_type="assessment_formula_version",
                subject_id=str(ver.id),
                progress_total=3,
                stage_label="已排队，等待解析考核方案文档",
            ),
        )
        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.ASSESSMENT_FORMULA_EXTRACT_REQUESTED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=actor_account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="assessment_formula_version",
            target_id=ver.id,
            detail={
                "scheme_id": str(scheme.id),
                "effective_month": ver.effective_month,
                "version_no": ver.version_no,
                "source_file_id": str(ver.source_file_id),
            },
        )
        await tenant_session.flush()

        # 所有校验与数据库落盘完成后再释放旧文件并移动新暂存文件，确保事务回滚时零磁盘污染
        if replacing_source_file and payload.source_file_id is not None:
            if old_source_file_id is not None:
                await files_service.release_specific_files(
                    tenant_session,
                    file_ids=[old_source_file_id],
                    tenant_id=fresh_ctx.tenant_id,
                    object_type=_BOUND_OBJECT_TYPE_FORMULA_VERSION,
                    object_id=str(ver.id),
                    now=now,
                )
            await _bind_scheme_source_file(
                tenant_session,
                source_file_id=payload.source_file_id,
                owner_account_id=actor_account_id,
                formula_version_id=ver.id,
                tenant_id=fresh_ctx.tenant_id,
                storage_root=storage_root,
                now=now,
            )

        await tenant_session.commit()
        return TriggerFormulaExtractionResponse(
            formula_version_id=ver.id,
            status=AssessmentFormulaVersionStatus(ver.status),
            task_business_op_id=business_op_id,
            row_version=ver.row_version,
        )
    except BaseException:
        await _rollback_sessions(tenant_session, platform_session)
        raise


async def _find_latest_published_baseline(
    tenant_session: AsyncSession,
    *,
    scheme_id: UUID,
    effective_month: str,
    exclude_version_id: UUID | None = None,
    baseline_version_id: UUID | None = None,
) -> AssessmentFormulaVersion | None:
    if baseline_version_id is not None:
        return (
            await tenant_session.execute(
                select(AssessmentFormulaVersion).where(
                    AssessmentFormulaVersion.id == baseline_version_id,
                    AssessmentFormulaVersion.scheme_id == scheme_id,
                )
            )
        ).scalar_one_or_none()

    # 优先取早于当前生效月份的最新已发布版本；若不存在再回退同月历史已发布/已被替代版本
    prev_month_stmt = (
        select(AssessmentFormulaVersion)
        .where(
            AssessmentFormulaVersion.scheme_id == scheme_id,
            AssessmentFormulaVersion.status == AssessmentFormulaVersionStatus.PUBLISHED.value,
            AssessmentFormulaVersion.effective_month < effective_month,
        )
        .order_by(
            AssessmentFormulaVersion.effective_month.desc(),
            AssessmentFormulaVersion.version_no.desc(),
        )
        .limit(1)
    )
    prev = (await tenant_session.execute(prev_month_stmt)).scalar_one_or_none()
    if prev is not None:
        return prev

    fallback_stmt = select(AssessmentFormulaVersion).where(
        AssessmentFormulaVersion.scheme_id == scheme_id,
        AssessmentFormulaVersion.status.in_(
            (AssessmentFormulaVersionStatus.PUBLISHED.value, AssessmentFormulaVersionStatus.SUPERSEDED.value)
        ),
        AssessmentFormulaVersion.effective_month <= effective_month,
    )
    if exclude_version_id is not None:
        fallback_stmt = fallback_stmt.where(AssessmentFormulaVersion.id != exclude_version_id)
    return (
        await tenant_session.execute(
            fallback_stmt.order_by(
                AssessmentFormulaVersion.effective_month.desc(),
                AssessmentFormulaVersion.version_no.desc(),
            ).limit(1)
        )
    ).scalar_one_or_none()


async def _update_task_progress_safe(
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
                total=3,
                stage_label=stage_label,
                force=True,
            )
    except Exception:
        logger.debug("更新考核方案 AI 提取任务进度失败，忽略次生错误", exc_info=True)


async def execute_extract_formula_task(
    *,
    platform_session_factory: async_sessionmaker[AsyncSession],
    payload: AssessmentExtractFormulaPayload,
    storage_root: Path,
    secret_box: SecretBox,
    app_env: AppEnv,
    settings: Settings | None = None,
    engine_pool: TenantEnginePool | None = None,
    business_op_id: UUID | None = None,
    clock: UtcClock = utc_now,
    inner_model_builder: InnerModelBuilder | None = None,
) -> bool:
    """Procrastinate 异步任务执行体：解析文档 -> 外发脱敏 -> AI 结构化提取 -> 落库并重置确认/试算。"""
    now = read_clock(clock)
    async with (
        platform_session_factory() as p_sess,
        open_tenant_session(payload.tenant_id, platform_session=p_sess, engine_pool=engine_pool, now=now) as t_sess,
    ):
        await p_sess.rollback()
        await ensure_tenant_config_loaded(payload.tenant_id, tenant_session=t_sess)
        scheme = (
            await t_sess.execute(select(AssessmentScheme).where(AssessmentScheme.id == payload.scheme_id))
        ).scalar_one_or_none()
        ver = (
            await t_sess.execute(
                select(AssessmentFormulaVersion).where(
                    AssessmentFormulaVersion.id == payload.formula_version_id,
                    AssessmentFormulaVersion.scheme_id == payload.scheme_id,
                )
            )
        ).scalar_one_or_none()
        if scheme is None or ver is None:
            raise AppError(ErrorCode.NOT_FOUND, "考核方案或公式版本不存在，提取任务中止")
        if ver.status in _IMMUTABLE_STATUSES:
            # 幂等保护：若该版本已发布，绝不覆写已锁定内容
            return True
        if ver.source_file_id is None:
            raise AppError(ErrorCode.VALIDATION_FAILED, "公式版本未绑定考核方案文档")

        file_row = await files_service.get_stored_file_by_id(t_sess, ver.source_file_id)
        if file_row is None:
            raise AppError(ErrorCode.NOT_FOUND, "绑定的考核方案文档已丢失")

        # 读取白名单业务数据源的表/列结构元数据（绝不含任何员工明细行）
        ds_tables_meta: list[dict[str, Any]] = []
        if ver.data_source_id is not None and settings is not None:
            ds_row = (
                await t_sess.execute(select(TenantDataSource).where(TenantDataSource.id == ver.data_source_id))
            ).scalar_one_or_none()
            if ds_row is not None and ds_row.status == DataSourceStatus.ENABLED.value:
                with contextlib.suppress(Exception):
                    # 仅尝试探测白名单结构；若外部测试库不可达则回退仅传白名单表名列表
                    ds_tables_meta = [{"table_name": tbl, "columns": []} for tbl in ds_row.allowed_tables]
                    if ds_row.allowed_tables:
                        inspected = await data_sources_service.inspect_data_source_tables_internal(
                            t_sess,
                            tenant_id=payload.tenant_id,
                            data_source_id=ds_row.id,
                            secret_box=secret_box,
                            settings=settings,
                        )
                        ds_tables_meta = [
                            {
                                "table_name": tbl.table_name,
                                "columns": [
                                    {
                                        "column_name": c.column_name,
                                        "data_type": c.data_type,
                                        "udt_name": c.udt_name,
                                        "is_nullable": c.is_nullable,
                                    }
                                    for c in tbl.columns
                                ],
                            }
                            for tbl in inspected.tables
                        ]

        prev_baseline = await _find_latest_published_baseline(
            t_sess,
            scheme_id=scheme.id,
            effective_month=ver.effective_month,
            exclude_version_id=ver.id,
        )
        prev_formula_dump = prev_baseline.formula_definition if prev_baseline is not None else None
        scheme_code = scheme.code
        scheme_name = scheme.name
        effective_month = ver.effective_month
        version_no = ver.version_no
        file_ext = file_row.extension
        # 在回滚前将已加载的 StoredFile 实体从会话剥离，避免 rollback 过期属性导致离线读取磁盘时报 DetachedInstanceError
        t_sess.expunge(file_row)
        await t_sess.rollback()

    await _update_task_progress_safe(
        platform_session_factory,
        tenant_id=payload.tenant_id,
        business_op_id=business_op_id,
        progress_current=1,
        stage_label="正在安全解析考核方案文档正文",
    )

    try:
        raw_bytes = await asyncio.to_thread(
            files_service.read_tenant_file_bytes,
            file_row,
            tenant_id=payload.tenant_id,
            storage_root=storage_root,
        )
        document_text = await asyncio.to_thread(extract_document_text, raw_bytes, extension=file_ext)

        await _update_task_progress_safe(
            platform_session_factory,
            tenant_id=payload.tenant_id,
            business_op_id=business_op_id,
            progress_current=2,
            stage_label="正在经 AI 网关脱敏并提取结构化考核公式",
        )

        egress_payload: dict[str, Any] = {
            "scheme_code": scheme_code,
            "scheme_name": scheme_name,
            "effective_month": effective_month,
            "version_no": version_no,
            "document_extension": file_ext,
            "document_text": document_text,
            "data_source_tables": ds_tables_meta,
        }
        if prev_formula_dump is not None:
            egress_payload["previous_formula"] = prev_formula_dump

        extracted_formula, _run_id = await ai_service.run_assessment_formula_extraction(
            platform_session_factory=platform_session_factory,
            tenant_id=payload.tenant_id,
            account_id=payload.initiator_account_id,
            employee_id=payload.initiator_employee_id,
            egress_payload=egress_payload,
            output_model=FormulaDefinition,
            post_validate=lambda out: validate_extracted_formula(
                out,
                scheme_code=scheme_code,
                scheme_name=scheme_name,
                effective_month=effective_month,
                version_no=version_no,
            ),
            app_env=app_env,
            secret_box=secret_box,
            engine_pool=engine_pool,
            clock=clock,
            inner_model_builder=inner_model_builder,
            deterministic_model=build_deterministic_extraction_model(),
        )
    except Exception as exc:
        err_msg = exc.message if isinstance(exc, AppError) else f"考核方案 AI 提取失败：{type(exc).__name__}"
        fail_now = read_clock(clock)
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
            ver_fail = (
                await t_fail.execute(
                    select(AssessmentFormulaVersion)
                    .where(AssessmentFormulaVersion.id == payload.formula_version_id)
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if ver_fail is not None and ver_fail.status == AssessmentFormulaVersionStatus.EXTRACTING.value:
                ver_fail.status = (
                    AssessmentFormulaVersionStatus.PENDING_CONFIRMATION.value
                    if ver_fail.formula_definition is not None
                    else AssessmentFormulaVersionStatus.DRAFT.value
                )
                ver_fail.extraction_error = err_msg[:1000]
                ver_fail.row_version += 1
                ver_fail.updated_at = fail_now
                await t_fail.commit()
        raise

    new_hash = compute_definition_hash(extracted_formula)
    done_now = read_clock(clock)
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
        ver_done = (
            await t_done.execute(
                select(AssessmentFormulaVersion)
                .where(AssessmentFormulaVersion.id == payload.formula_version_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if ver_done is None or ver_done.status != AssessmentFormulaVersionStatus.EXTRACTING.value:
            await t_done.rollback()
            return True

        # 重置历史逐指标确认记录与试算结果（新提取的公式必须重新逐条人工确认并试算）
        await t_done.execute(
            delete(AssessmentFormulaMetricConfirmation).where(
                AssessmentFormulaMetricConfirmation.formula_version_id == ver_done.id
            )
        )

        ver_done.formula_definition = extracted_formula.model_dump(mode="json")
        ver_done.definition_hash = new_hash
        ver_done.confirmed_metric_codes = []
        ver_done.trial_passed = False
        ver_done.trial_passed_hash = None
        ver_done.trial_summary = None
        ver_done.extraction_error = None
        ver_done.status = AssessmentFormulaVersionStatus.PENDING_CONFIRMATION.value
        ver_done.row_version += 1
        ver_done.updated_at = done_now
        await t_done.flush()

        await write_tenant_audit(
            t_done,
            action=TenantAuditAction.ASSESSMENT_FORMULA_EXTRACTED,
            actor_type=TenantAuditActorType.SYSTEM,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="assessment_formula_version",
            target_id=ver_done.id,
            detail={
                "scheme_id": str(ver_done.scheme_id),
                "effective_month": ver_done.effective_month,
                "version_no": ver_done.version_no,
                "metric_count": len(extracted_formula.metrics),
                "definition_hash": new_hash,
            },
        )
        await t_done.commit()

    await _update_task_progress_safe(
        platform_session_factory,
        tenant_id=payload.tenant_id,
        business_op_id=business_op_id,
        progress_current=3,
        stage_label="提取完成，等待人工逐条确认指标",
    )
    return True


# ===========================================================================
# 3. 月度公式自动 Diff 对比
# ===========================================================================


async def get_formula_diff(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    *,
    scheme_id: UUID,
    version_id: UUID,
    baseline_version_id: UUID | None = None,
) -> FormulaDiffResponse:
    """将目标公式版本与同方案上一已发布版本（或指定基线版本）自动对比，归类新增/取消/变更/不变指标。"""
    aligned_ctx = await align_read_grants_to_snapshot(ctx, tenant_session)
    scheme = (
        await tenant_session.execute(select(AssessmentScheme).where(AssessmentScheme.id == scheme_id))
    ).scalar_one_or_none()
    if scheme is None:
        raise AppError(ErrorCode.NOT_FOUND, _SCHEME_NOT_FOUND_MSG)
    await _check_scheme_access(
        tenant_session,
        aligned_ctx,
        scheme,
        permission_for_scope=ASSESSMENT_SCHEME_READ,
        require_edit=False,
    )

    ver = (
        await tenant_session.execute(
            select(AssessmentFormulaVersion).where(
                AssessmentFormulaVersion.id == version_id,
                AssessmentFormulaVersion.scheme_id == scheme.id,
            )
        )
    ).scalar_one_or_none()
    if ver is None:
        raise AppError(ErrorCode.NOT_FOUND, _VERSION_NOT_FOUND_MSG)
    if ver.formula_definition is None:
        raise AppError(
            ErrorCode.ASSESSMENT_STATE_CONFLICT,
            "当前公式版本尚未生成公式定义，无法执行对比",
            detail={"status": ver.status},
        )

    baseline_ver = await _find_latest_published_baseline(
        tenant_session,
        scheme_id=scheme.id,
        effective_month=ver.effective_month,
        exclude_version_id=ver.id,
        baseline_version_id=baseline_version_id,
    )
    if baseline_version_id is not None and baseline_ver is None:
        raise AppError(ErrorCode.NOT_FOUND, "指定的对比基线公式版本不存在")

    current_def = FormulaDefinition.model_validate(ver.formula_definition)
    baseline_def = (
        FormulaDefinition.model_validate(baseline_ver.formula_definition)
        if baseline_ver is not None and baseline_ver.formula_definition is not None
        else None
    )
    return diff_formula_definitions(
        formula_version_id=ver.id,
        effective_month=ver.effective_month,
        current=current_def,
        baseline=baseline_def,
        baseline_version_id=baseline_ver.id if baseline_ver is not None else None,
        baseline_effective_month=baseline_ver.effective_month if baseline_ver is not None else None,
        baseline_version_no=baseline_ver.version_no if baseline_ver is not None else None,
    )


# ===========================================================================
# 4. 编辑公式草稿（自动失效变更指标确认与试算结果）& 逐条人工确认
# ===========================================================================


async def update_formula_draft(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    scheme_id: UUID,
    version_id: UUID,
    payload: UpdateFormulaDraftRequest,
    clock: UtcClock = utc_now,
) -> AssessmentFormulaVersionItem:
    """编辑未发布公式草稿：任何指标定义变化立即失效该指标的确认，且任何定义变化均重置试算通过状态。"""
    ctx.require_human_account_id(_SERVICE_ACCOUNT_WRITE_FORBIDDEN_MSG)
    now = read_clock(clock)
    try:
        guard = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=ASSESSMENT_FORMULA_EDIT,
            clock=lambda: now,
        )
        fresh_ctx = guard.ctx
        actor_account_id = fresh_ctx.require_human_account_id(_SERVICE_ACCOUNT_WRITE_FORBIDDEN_MSG)

        scheme = (
            await tenant_session.execute(select(AssessmentScheme).where(AssessmentScheme.id == scheme_id))
        ).scalar_one_or_none()
        if scheme is None:
            raise AppError(ErrorCode.NOT_FOUND, _SCHEME_NOT_FOUND_MSG)
        await _check_scheme_access(
            tenant_session,
            fresh_ctx,
            scheme,
            permission_for_scope=ASSESSMENT_FORMULA_EDIT,
            require_edit=True,
        )

        ver = (
            await tenant_session.execute(
                select(AssessmentFormulaVersion)
                .where(
                    AssessmentFormulaVersion.id == version_id,
                    AssessmentFormulaVersion.scheme_id == scheme.id,
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if ver is None:
            raise AppError(ErrorCode.NOT_FOUND, _VERSION_NOT_FOUND_MSG)

        await _reconcile_pending_approval_if_ended(tenant_session, platform_session, ver, now=now)
        _assert_version_mutable(ver)
        _assert_row_version(ver, payload.expected_row_version)

        if payload.data_source_id is not None:
            await _validate_data_source_exists(tenant_session, payload.data_source_id)
            ver.data_source_id = payload.data_source_id

        try:
            aligned = payload.formula_definition.model_copy(
                update={
                    "formula_code": scheme.code.replace("-", "_"),
                    "version": ver.version_no,
                    "effective_month": ver.effective_month,
                }
            )
            aligned = FormulaDefinition.model_validate(aligned.model_dump(mode="python"))
        except ValidationError as exc:
            first_msg = exc.errors()[0].get("msg", "公式结构校验未通过") if exc.errors() else "公式结构校验未通过"
            _raise_field_error(
                ("body", "formula_definition"),
                "invalid_formula_definition",
                f"考核公式定义校验未通过：{first_msg}",
            )
        new_hash = compute_definition_hash(aligned)
        new_metric_hashes = {m.code: compute_metric_hash(m) for m in aligned.metrics}

        existing_confs = list(
            (
                await tenant_session.execute(
                    select(AssessmentFormulaMetricConfirmation).where(
                        AssessmentFormulaMetricConfirmation.formula_version_id == ver.id
                    )
                )
            )
            .scalars()
            .all()
        )
        invalidated_ids: list[UUID] = []
        surviving_confs: list[AssessmentFormulaMetricConfirmation] = []
        for conf in existing_confs:
            expected_mhash = new_metric_hashes.get(conf.metric_code)
            if expected_mhash is None or conf.metric_hash != expected_mhash:
                invalidated_ids.append(conf.id)
            else:
                surviving_confs.append(conf)
        invalidated_count = len(invalidated_ids)
        if invalidated_ids:
            await tenant_session.execute(
                delete(AssessmentFormulaMetricConfirmation).where(
                    AssessmentFormulaMetricConfirmation.id.in_(tuple(invalidated_ids))
                )
            )

        definition_changed = new_hash != ver.definition_hash
        ver.formula_definition = aligned.model_dump(mode="json")
        ver.definition_hash = new_hash
        ver.confirmed_metric_codes = sorted({c.metric_code for c in surviving_confs})
        if definition_changed or invalidated_count > 0:
            # 任何公式变更均立即重置试算门禁，强制重新通过标准答案试算
            ver.trial_passed = False
            ver.trial_passed_hash = None
            ver.trial_summary = None
            ver.status = AssessmentFormulaVersionStatus.PENDING_CONFIRMATION.value
        elif ver.status == AssessmentFormulaVersionStatus.DRAFT.value:
            ver.status = AssessmentFormulaVersionStatus.PENDING_CONFIRMATION.value

        ver.row_version += 1
        ver.updated_at = now
        await tenant_session.flush()

        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.ASSESSMENT_FORMULA_UPDATED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=actor_account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="assessment_formula_version",
            target_id=ver.id,
            detail={
                "scheme_id": str(scheme.id),
                "effective_month": ver.effective_month,
                "version_no": ver.version_no,
                "definition_hash": new_hash,
                "invalidated_confirmations": invalidated_count,
            },
        )
        await tenant_session.refresh(ver)
        await tenant_session.commit()
        return _serialize_formula_version(ver, surviving_confs)
    except BaseException:
        await _rollback_sessions(tenant_session, platform_session)
        raise


async def confirm_formula_metrics(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    scheme_id: UUID,
    version_id: UUID,
    payload: ConfirmFormulaMetricsRequest,
    clock: UtcClock = utc_now,
) -> AssessmentFormulaVersionItem:
    """逐条人工确认考核公式指标（绑定指标当前规范化哈希，防确认后篡改）。"""
    ctx.require_human_account_id(_SERVICE_ACCOUNT_WRITE_FORBIDDEN_MSG)
    now = read_clock(clock)
    try:
        guard = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=ASSESSMENT_FORMULA_EDIT,
            clock=lambda: now,
        )
        fresh_ctx = guard.ctx
        actor_account_id = fresh_ctx.require_human_account_id(_SERVICE_ACCOUNT_WRITE_FORBIDDEN_MSG)

        scheme = (
            await tenant_session.execute(select(AssessmentScheme).where(AssessmentScheme.id == scheme_id))
        ).scalar_one_or_none()
        if scheme is None:
            raise AppError(ErrorCode.NOT_FOUND, _SCHEME_NOT_FOUND_MSG)
        await _check_scheme_access(
            tenant_session,
            fresh_ctx,
            scheme,
            permission_for_scope=ASSESSMENT_FORMULA_EDIT,
            require_edit=True,
        )

        ver = (
            await tenant_session.execute(
                select(AssessmentFormulaVersion)
                .where(
                    AssessmentFormulaVersion.id == version_id,
                    AssessmentFormulaVersion.scheme_id == scheme.id,
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if ver is None:
            raise AppError(ErrorCode.NOT_FOUND, _VERSION_NOT_FOUND_MSG)

        await _reconcile_pending_approval_if_ended(tenant_session, platform_session, ver, now=now)
        _assert_version_mutable(ver)
        _assert_row_version(ver, payload.expected_row_version)

        if ver.formula_definition is None or ver.definition_hash is None:
            raise AppError(ErrorCode.ASSESSMENT_STATE_CONFLICT, "公式尚未生成或录入，无法确认指标")

        formula = FormulaDefinition.model_validate(ver.formula_definition)
        metrics_by_code = {m.code: m for m in formula.metrics}
        requested_codes = list(dict.fromkeys(code.strip() for code in payload.metric_codes if code.strip()))
        unknown_codes = [c for c in requested_codes if c not in metrics_by_code]
        if unknown_codes:
            _raise_field_error(
                ("body", "metric_codes"),
                "unknown_metric_code",
                f"包含当前公式中不存在的指标编码：{'、'.join(unknown_codes)}",
            )

        existing_rows = list(
            (
                await tenant_session.execute(
                    select(AssessmentFormulaMetricConfirmation).where(
                        AssessmentFormulaMetricConfirmation.formula_version_id == ver.id
                    )
                )
            )
            .scalars()
            .all()
        )
        existing_by_code = {r.metric_code: r for r in existing_rows}

        for code in requested_codes:
            mhash = compute_metric_hash(metrics_by_code[code])
            row = existing_by_code.get(code)
            if row is None:
                row = AssessmentFormulaMetricConfirmation(
                    id=uuid4(),
                    formula_version_id=ver.id,
                    metric_code=code,
                    metric_hash=mhash,
                    confirmed_by_employee_id=fresh_ctx.employee_id,
                    confirmed_at=now,
                )
                tenant_session.add(row)
                existing_by_code[code] = row
            else:
                row.metric_hash = mhash
                row.confirmed_by_employee_id = fresh_ctx.employee_id
                row.confirmed_at = now

        all_rows = list(existing_by_code.values())
        _items, valid_codes, all_confirmed = _compute_valid_confirmations(formula, all_rows)
        ver.confirmed_metric_codes = valid_codes
        if all_confirmed and ver.trial_passed and ver.trial_passed_hash == ver.definition_hash:
            ver.status = AssessmentFormulaVersionStatus.READY_FOR_APPROVAL.value
        else:
            ver.status = AssessmentFormulaVersionStatus.PENDING_CONFIRMATION.value

        ver.row_version += 1
        ver.updated_at = now
        await tenant_session.flush()

        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.ASSESSMENT_FORMULA_METRICS_CONFIRMED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=actor_account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="assessment_formula_version",
            target_id=ver.id,
            detail={
                "scheme_id": str(scheme.id),
                "effective_month": ver.effective_month,
                "version_no": ver.version_no,
                "confirmed_count": len(valid_codes),
                "total_metrics": len(formula.metrics),
            },
        )
        await tenant_session.refresh(ver)
        await tenant_session.commit()
        return _serialize_formula_version(ver, all_rows)
    except BaseException:
        await _rollback_sessions(tenant_session, platform_session)
        raise


# ===========================================================================
# 5. 标准答案样本试算（调用纯 Polars 引擎 runner.py）
# ===========================================================================


def _build_polars_schema_for_formula(formula: FormulaDefinition) -> dict[str, pl.DataType]:
    mapping: dict[str, pl.DataType] = {}
    for spec in formula.inputs:
        if spec.data_type is InputColumnType.STRING:
            mapping[spec.column_name] = pl.String()
        elif spec.data_type is InputColumnType.INT:
            mapping[spec.column_name] = pl.Int64()
        elif spec.data_type is InputColumnType.FLOAT:
            mapping[spec.column_name] = pl.Float64()
        else:
            mapping[spec.column_name] = pl.String()
    return mapping


def _execute_trial_in_temp_parquet(
    formula: FormulaDefinition,
    sample_rows: Sequence[dict[str, float | int | str | None]],
) -> AssessmentRunResult:
    """在隔离临时目录将样本行落盘为 Parquet 快照并调用纯计算引擎 app/engine/runner.py 执行试算。"""
    required_cols = {spec.column_name for spec in formula.inputs if spec.required}
    for idx, row in enumerate(sample_rows):
        missing = sorted(col for col in required_cols if col not in row)
        if missing:
            missing_json: list[JsonValue] = list(missing)
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                f"第 {idx + 1} 条样本记录缺少必填输入列：{'、'.join(missing)}",
                detail={"row_index": idx, "missing_columns": missing_json},
            )

    schema = _build_polars_schema_for_formula(formula)
    normalized_rows: list[dict[str, Any]] = []
    for row in sample_rows:
        item: dict[str, Any] = {}
        for spec in formula.inputs:
            val = row.get(spec.column_name)
            if val is None and not spec.allow_null:
                raise AppError(
                    ErrorCode.VALIDATION_FAILED,
                    f"输入列 {spec.column_name} 不允许为空值",
                    detail={"column": spec.column_name},
                )
            if val is not None and spec.data_type is InputColumnType.FLOAT:
                item[spec.column_name] = float(val)
            elif val is not None and spec.data_type is InputColumnType.INT:
                item[spec.column_name] = int(val)
            elif val is not None and spec.data_type is InputColumnType.STRING:
                item[spec.column_name] = str(val)
            else:
                item[spec.column_name] = val
        normalized_rows.append(item)

    try:
        df = pl.DataFrame(normalized_rows, schema=schema)
    except Exception as exc:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            f"试算样本数据列类型与公式定义不匹配：{exc}",
        ) from None

    with tempfile.TemporaryDirectory(prefix="zghmvp-trial-") as tmp_dir:
        snapshot_path = Path(tmp_dir) / "trial_input.parquet"
        artifact = write_parquet_snapshot(df, snapshot_path)
        return run_assessment(
            formula,
            Path(artifact.snapshot_path),
            expected_sha256=artifact.sha256,
        )


async def trial_run_formula(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    scheme_id: UUID,
    version_id: UUID,
    payload: TrialRunFormulaRequest,
    clock: UtcClock = utc_now,
) -> TrialRunFormulaResponse:
    """执行标准答案样本试算：仅在全部指标均已确认且全部样本断言在容差内匹配时置 trial_passed=True 并解锁发布申请。"""
    ctx.require_human_account_id(_SERVICE_ACCOUNT_WRITE_FORBIDDEN_MSG)
    now = read_clock(clock)
    try:
        guard = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=ASSESSMENT_FORMULA_EDIT,
            clock=lambda: now,
        )
        fresh_ctx = guard.ctx
        actor_account_id = fresh_ctx.require_human_account_id(_SERVICE_ACCOUNT_WRITE_FORBIDDEN_MSG)

        scheme = (
            await tenant_session.execute(select(AssessmentScheme).where(AssessmentScheme.id == scheme_id))
        ).scalar_one_or_none()
        if scheme is None:
            raise AppError(ErrorCode.NOT_FOUND, _SCHEME_NOT_FOUND_MSG)
        await _check_scheme_access(
            tenant_session,
            fresh_ctx,
            scheme,
            permission_for_scope=ASSESSMENT_FORMULA_EDIT,
            require_edit=True,
        )

        ver = (
            await tenant_session.execute(
                select(AssessmentFormulaVersion)
                .where(
                    AssessmentFormulaVersion.id == version_id,
                    AssessmentFormulaVersion.scheme_id == scheme.id,
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if ver is None:
            raise AppError(ErrorCode.NOT_FOUND, _VERSION_NOT_FOUND_MSG)

        await _reconcile_pending_approval_if_ended(tenant_session, platform_session, ver, now=now)
        _assert_version_mutable(ver)
        _assert_row_version(ver, payload.expected_row_version)

        if ver.formula_definition is None or ver.definition_hash is None:
            raise AppError(ErrorCode.ASSESSMENT_STATE_CONFLICT, "公式尚未生成或录入，无法执行样本试算")

        formula = FormulaDefinition.model_validate(ver.formula_definition)
        conf_map = await _load_confirmations_map(tenant_session, (ver.id,))
        _conf_items, valid_codes, all_confirmed = _compute_valid_confirmations(formula, conf_map.get(ver.id, ()))

        run_result = await asyncio.to_thread(_execute_trial_in_temp_parquet, formula, payload.sample_rows)
        records_by_emp = {rec.employee_no: rec for rec in run_result.records}
        tolerance = 10.0 ** (-formula.precision_scale)
        eps = 1e-12

        comparisons: list[TrialRunEmployeeComparison] = []
        all_expectations_passed = True
        for exp in payload.expectations:
            rec = records_by_emp.get(exp.employee_no)
            if rec is None:
                _raise_field_error(
                    ("body", "expectations"),
                    "expectation_employee_not_in_samples",
                    f"标准答案中的员工工号 {exp.employee_no} 未出现在 sample_rows 样本数据中",
                )

            if exp.expected_total_score is not None:
                total_delta = round(rec.total_score - exp.expected_total_score, 6)
                total_passed = abs(rec.total_score - exp.expected_total_score) <= tolerance + eps
            else:
                total_delta = None
                total_passed = True

            expected_metric_map = {em.metric_code: em.expected_final_score for em in exp.expected_metrics}
            actual_metric_map = {mt.metric_code: mt for mt in rec.metrics}
            unknown_exp_metrics = [mc for mc in expected_metric_map if mc not in actual_metric_map]
            if unknown_exp_metrics:
                _raise_field_error(
                    ("body", "expectations"),
                    "unknown_metric_code",
                    f"标准答案包含未声明的指标编码：{'、'.join(unknown_exp_metrics)}",
                )

            metric_comps: list[TrialRunMetricComparison] = []
            metrics_all_ok = True
            for mt in rec.metrics:
                exp_val = expected_metric_map.get(mt.metric_code)
                if exp_val is not None:
                    delta = round(mt.final_metric_score - exp_val, 6)
                    passed = abs(mt.final_metric_score - exp_val) <= tolerance + eps
                else:
                    delta = None
                    passed = True
                if not passed:
                    metrics_all_ok = False
                metric_comps.append(
                    TrialRunMetricComparison(
                        metric_code=mt.metric_code,
                        metric_name=mt.metric_name,
                        expected_final_score=exp_val,
                        actual_final_score=mt.final_metric_score,
                        passed=passed,
                        delta=delta,
                    )
                )

            emp_passed = total_passed and metrics_all_ok
            if not emp_passed:
                all_expectations_passed = False
            comparisons.append(
                TrialRunEmployeeComparison(
                    employee_no=rec.employee_no,
                    department_code=rec.department_code,
                    expected_total_score=exp.expected_total_score,
                    actual_total_score=rec.total_score,
                    total_passed=total_passed,
                    total_delta=total_delta,
                    metrics=metric_comps,
                    passed=emp_passed,
                )
            )

        trial_passed = all_confirmed and all_expectations_passed
        ver.confirmed_metric_codes = valid_codes
        ver.trial_passed = trial_passed
        ver.trial_passed_hash = ver.definition_hash if trial_passed else None
        ver.trial_summary = {
            "ran_at": now.isoformat(),
            "sample_count": len(payload.sample_rows),
            "expectation_count": len(payload.expectations),
            "all_metrics_confirmed": all_confirmed,
            "all_expectations_passed": all_expectations_passed,
            "trial_passed": trial_passed,
            "tolerance": tolerance,
            "definition_hash": ver.definition_hash,
        }
        ver.status = (
            AssessmentFormulaVersionStatus.READY_FOR_APPROVAL.value
            if trial_passed
            else AssessmentFormulaVersionStatus.PENDING_CONFIRMATION.value
        )
        ver.row_version += 1
        ver.updated_at = now
        await tenant_session.flush()

        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.ASSESSMENT_FORMULA_TRIAL_RUN,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=actor_account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="assessment_formula_version",
            target_id=ver.id,
            detail={
                "scheme_id": str(scheme.id),
                "effective_month": ver.effective_month,
                "version_no": ver.version_no,
                "sample_count": len(payload.sample_rows),
                "trial_passed": trial_passed,
            },
        )
        await tenant_session.commit()
        return TrialRunFormulaResponse(
            formula_version_id=ver.id,
            definition_hash=ver.definition_hash,
            all_metrics_confirmed=all_confirmed,
            all_expectations_passed=all_expectations_passed,
            trial_passed=trial_passed,
            status=AssessmentFormulaVersionStatus(ver.status),
            row_version=ver.row_version,
            tolerance=tolerance,
            comparisons=comparisons,
            run_result=run_result,
        )
    except BaseException:
        await _rollback_sessions(tenant_session, platform_session)
        raise


# ===========================================================================
# 6. 双人高危审批发布门禁、执行器与修订版本新建（version_no + 1）
# ===========================================================================


async def prepare_formula_publish_approval(
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    ctx: TenantContext,
    formula_version_id: UUID,
    expected_row_version: int | None,
    approval_id: UUID,
    now: datetime,
    expected_scheme_id: UUID | None = None,
) -> tuple[dict[str, object], dict[str, object]]:
    """供高危审批发起路径调用：核验确认与试算哈希，锁定公式为 pending_approval 并返回 (snapshot, payload)。"""
    ver = (
        await tenant_session.execute(
            select(AssessmentFormulaVersion)
            .where(AssessmentFormulaVersion.id == formula_version_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if ver is None or (expected_scheme_id is not None and ver.scheme_id != expected_scheme_id):
        raise AppError(ErrorCode.NOT_FOUND, _VERSION_NOT_FOUND_MSG)

    scheme = (
        await tenant_session.execute(select(AssessmentScheme).where(AssessmentScheme.id == ver.scheme_id))
    ).scalar_one_or_none()
    if scheme is None:
        raise AppError(ErrorCode.NOT_FOUND, _SCHEME_NOT_FOUND_MSG)

    # 校验方案访问权与发起发布审批权（独立权限码 assessment:formula:publish_request 支持与编辑权职责分离）
    scheme_access = await _check_scheme_access(
        tenant_session,
        ctx,
        scheme,
        permission_for_scope=ASSESSMENT_SCHEME_READ,
        require_edit=False,
    )
    in_publish_domain = authorize_record(
        ctx,
        ASSESSMENT_FORMULA_PUBLISH_REQUEST,
        domain_id=scheme.department_id,
        owner_employee_id=scheme.owner_employee_id,
    )
    if scheme_access.via_manage_permission:
        can_request_publish = in_publish_domain
    else:
        # 方案所有者或显式 object_grants 协作者（如跨部门职责分离发布人）：
        # 同域命中拒绝规则时一律拦截，绝不允许通过全域持权绕过部门域拒绝策略。
        can_request_publish = in_publish_domain or (
            has_permission_anywhere(ctx, ASSESSMENT_FORMULA_PUBLISH_REQUEST)
            and not is_permission_denied_in_domain(
                ctx,
                ASSESSMENT_FORMULA_PUBLISH_REQUEST,
                domain_id=scheme.department_id,
            )
        )
    if not can_request_publish:
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "缺少发起考核公式发布审批权限（assessment:formula:publish_request）",
        )

    await _reconcile_pending_approval_if_ended(tenant_session, platform_session, ver, now=now)

    if ver.status in _IMMUTABLE_STATUSES:
        raise AppError(ErrorCode.ASSESSMENT_STATE_CONFLICT, _IMMUTABLE_PUBLISHED_MSG)
    if ver.status == AssessmentFormulaVersionStatus.PENDING_APPROVAL.value:
        raise AppError(
            ErrorCode.APPROVAL_STATE_CONFLICT,
            "该考核公式版本已存在待审批的发布申请，请勿重复发起",
            detail={"status": "pending", "reason": "duplicate_pending"},
        )
    if expected_row_version is not None:
        _assert_row_version(ver, expected_row_version)

    parsed = _parse_formula_definition(ver.formula_definition)
    conf_map = await _load_confirmations_map(tenant_session, (ver.id,))
    _items, valid_codes, all_confirmed = _compute_valid_confirmations(parsed, conf_map.get(ver.id, ()))
    current_hash = compute_definition_hash(parsed) if parsed is not None else None
    trial_ok = (
        bool(ver.trial_passed)
        and current_hash is not None
        and ver.definition_hash == current_hash
        and ver.trial_passed_hash == current_hash
    )
    if (
        ver.status != AssessmentFormulaVersionStatus.READY_FOR_APPROVAL.value
        or not all_confirmed
        or not trial_ok
        or current_hash is None
    ):
        raise AppError(
            ErrorCode.ASSESSMENT_STATE_CONFLICT,
            _PUBLISH_PREREQ_NOT_MET_MSG,
            detail={
                "status": ver.status,
                "all_metrics_confirmed": all_confirmed,
                "trial_passed": trial_ok,
            },
        )

    ver.confirmed_metric_codes = valid_codes
    ver.status = AssessmentFormulaVersionStatus.PENDING_APPROVAL.value
    ver.pending_approval_id = approval_id
    ver.row_version += 1
    ver.updated_at = now
    await tenant_session.flush()

    target_snapshot: dict[str, object] = {
        "formula_version_id": str(ver.id),
        "scheme_id": str(scheme.id),
        "scheme_code": scheme.code,
        "scheme_name": scheme.name,
        "effective_month": ver.effective_month,
        "version_no": ver.version_no,
        "definition_hash": current_hash,
        "tenant_code": ctx.tenant_code,
        "tenant_name": ctx.tenant_name,
    }
    action_payload: dict[str, object] = {
        "formula_version_id": str(ver.id),
        "scheme_id": str(scheme.id),
        "expected_definition_hash": current_hash,
    }
    return target_snapshot, action_payload


async def unlock_formula_after_approval_ended(
    tenant_session: AsyncSession,
    *,
    formula_version_id: UUID,
    approval_id: UUID,
    now: datetime,
) -> None:
    """高危发布审批被驳回、撤回、过期或执行失败时，将公式版本从 pending_approval 恢复为可编辑/待审批状态。"""
    ver = (
        await tenant_session.execute(
            select(AssessmentFormulaVersion)
            .where(AssessmentFormulaVersion.id == formula_version_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if ver is None or ver.status != AssessmentFormulaVersionStatus.PENDING_APPROVAL.value:
        return
    if ver.pending_approval_id is not None and ver.pending_approval_id != approval_id:
        return

    parsed = _parse_formula_definition(ver.formula_definition)
    conf_map = await _load_confirmations_map(tenant_session, (ver.id,))
    _items, valid_codes, all_confirmed = _compute_valid_confirmations(parsed, conf_map.get(ver.id, ()))
    current_hash = compute_definition_hash(parsed) if parsed is not None else None
    trial_ok = (
        bool(ver.trial_passed)
        and current_hash is not None
        and ver.definition_hash == current_hash
        and ver.trial_passed_hash == current_hash
        and all_confirmed
    )
    ver.confirmed_metric_codes = valid_codes
    ver.status = (
        AssessmentFormulaVersionStatus.READY_FOR_APPROVAL.value
        if trial_ok
        else AssessmentFormulaVersionStatus.PENDING_CONFIRMATION.value
    )
    ver.pending_approval_id = None
    ver.row_version += 1
    ver.updated_at = now
    await tenant_session.flush()


async def publish_formula_execute(
    tenant_session: AsyncSession,
    *,
    formula_version_id: UUID,
    expected_definition_hash: str,
    approval_id: UUID,
    actor_account_id: UUID,
    actor_employee_id: UUID | None,
    now: datetime,
) -> dict[str, object]:
    """高危审批执行器：强校验公式定义哈希防篡改、确认与试算门禁，替代同月旧生效版本并永久锁定发布。"""
    ver = (
        await tenant_session.execute(
            select(AssessmentFormulaVersion)
            .where(AssessmentFormulaVersion.id == formula_version_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if ver is None:
        raise AppError(ErrorCode.NOT_FOUND, _VERSION_NOT_FOUND_MSG)
    if ver.status != AssessmentFormulaVersionStatus.PENDING_APPROVAL.value:
        raise AppError(
            ErrorCode.ASSESSMENT_STATE_CONFLICT,
            "考核公式版本已不在待审批发布状态，无法执行发布",
            detail={"status": ver.status},
        )
    if ver.formula_definition is None or ver.definition_hash is None:
        raise AppError(ErrorCode.ASSESSMENT_STATE_CONFLICT, "考核公式定义缺失，无法发布")

    try:
        parsed = FormulaDefinition.model_validate(ver.formula_definition)
    except ValidationError:
        raise AppError(ErrorCode.ASSESSMENT_STATE_CONFLICT, "考核公式定义校验未通过，无法发布") from None

    actual_hash = compute_definition_hash(parsed)
    if actual_hash != ver.definition_hash or actual_hash != expected_definition_hash:
        raise AppError(
            ErrorCode.ASSESSMENT_STATE_CONFLICT,
            "考核公式定义哈希与审批单锁定快照不一致（疑似已被篡改），已拒绝发布",
            detail={"expected_hash": expected_definition_hash, "actual_hash": actual_hash},
        )

    conf_map = await _load_confirmations_map(tenant_session, (ver.id,))
    _items, valid_codes, all_confirmed = _compute_valid_confirmations(parsed, conf_map.get(ver.id, ()))
    if not all_confirmed or not ver.trial_passed or ver.trial_passed_hash != actual_hash:
        raise AppError(ErrorCode.ASSESSMENT_STATE_CONFLICT, _PUBLISH_PREREQ_NOT_MET_MSG)

    # 将同方案同月份既有 published 版本原子流转为 superseded（保留其不可变历史载荷供追溯）
    prior_published = (
        await tenant_session.execute(
            select(AssessmentFormulaVersion)
            .where(
                AssessmentFormulaVersion.scheme_id == ver.scheme_id,
                AssessmentFormulaVersion.effective_month == ver.effective_month,
                AssessmentFormulaVersion.status == AssessmentFormulaVersionStatus.PUBLISHED.value,
                AssessmentFormulaVersion.id != ver.id,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    superseded_version_no: int | None = None
    if prior_published is not None:
        superseded_version_no = prior_published.version_no
        prior_published.status = AssessmentFormulaVersionStatus.SUPERSEDED.value
        prior_published.row_version += 1
        prior_published.updated_at = now
        await tenant_session.flush()

    ver.confirmed_metric_codes = valid_codes
    ver.status = AssessmentFormulaVersionStatus.PUBLISHED.value
    ver.published_at = now
    ver.published_approval_id = approval_id
    ver.pending_approval_id = None
    ver.row_version += 1
    ver.updated_at = now
    await tenant_session.flush()

    await write_tenant_audit(
        tenant_session,
        action=TenantAuditAction.ASSESSMENT_FORMULA_PUBLISHED,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=actor_account_id,
        actor_employee_id=actor_employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="assessment_formula_version",
        target_id=ver.id,
        detail={
            "scheme_id": str(ver.scheme_id),
            "effective_month": ver.effective_month,
            "version_no": ver.version_no,
            "definition_hash": actual_hash,
            "approval_id": str(approval_id),
            "superseded_version_no": superseded_version_no,
        },
    )
    return {
        "formula_version_id": str(ver.id),
        "scheme_id": str(ver.scheme_id),
        "effective_month": ver.effective_month,
        "version_no": ver.version_no,
        "definition_hash": actual_hash,
        "superseded_version_no": superseded_version_no,
    }


async def request_formula_publish(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    scheme_id: UUID,
    version_id: UUID,
    payload: RequestFormulaPublishRequest,
    clock: UtcClock = utc_now,
) -> ApprovalDetail:
    """在公式详情入口发起双人高危发布审批（委托 approvals.service 创建并锁定 definition_hash）。"""
    # 禁止在 enter_tenant_write_guard 之前开启租户库事务；
    # scheme_id 归属校验交由守卫后的 prepare_formula_publish_approval 执行。
    from app.modules.approvals import service as approvals_service

    return await approvals_service.create_formula_publish_approval(
        ctx,
        tenant_session,
        platform_session,
        formula_version_id=version_id,
        expected_scheme_id=scheme_id,
        expected_row_version=payload.expected_row_version,
        reason=payload.reason,
        clock=clock,
    )


async def create_formula_revision(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    scheme_id: UUID,
    version_id: UUID,
    payload: CreateFormulaRevisionRequest,
    storage_root: Path,
    clock: UtcClock = utc_now,
) -> AssessmentFormulaVersionItem:
    """基于已发布或已被替代的不可变公式克隆新建修订版本（version_no + 1，重置确认与试算）。"""
    ctx.require_human_account_id(_SERVICE_ACCOUNT_WRITE_FORBIDDEN_MSG)
    now = read_clock(clock)
    try:
        guard = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=ASSESSMENT_FORMULA_EDIT,
            clock=lambda: now,
        )
        fresh_ctx = guard.ctx
        actor_account_id = fresh_ctx.require_human_account_id(_SERVICE_ACCOUNT_WRITE_FORBIDDEN_MSG)

        scheme = (
            await tenant_session.execute(
                select(AssessmentScheme)
                .where(AssessmentScheme.id == scheme_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if scheme is None:
            raise AppError(ErrorCode.NOT_FOUND, _SCHEME_NOT_FOUND_MSG)
        await _check_scheme_access(
            tenant_session,
            fresh_ctx,
            scheme,
            permission_for_scope=ASSESSMENT_FORMULA_EDIT,
            require_edit=True,
        )

        source_ver = (
            await tenant_session.execute(
                select(AssessmentFormulaVersion).where(
                    AssessmentFormulaVersion.id == version_id,
                    AssessmentFormulaVersion.scheme_id == scheme.id,
                )
            )
        ).scalar_one_or_none()
        if source_ver is None:
            raise AppError(ErrorCode.NOT_FOUND, _VERSION_NOT_FOUND_MSG)
        if source_ver.status not in _IMMUTABLE_STATUSES:
            raise AppError(
                ErrorCode.ASSESSMENT_STATE_CONFLICT,
                "仅已发布或已被替代的公式版本支持新建修订版本，草稿版本可直接编辑",
                detail={"status": source_ver.status},
            )
        if source_ver.formula_definition is None:
            raise AppError(ErrorCode.ASSESSMENT_STATE_CONFLICT, "源公式版本缺少公式定义，无法新建修订版本")

        max_ver = await tenant_session.scalar(
            select(func.max(AssessmentFormulaVersion.version_no)).where(
                AssessmentFormulaVersion.scheme_id == scheme.id,
                AssessmentFormulaVersion.effective_month == source_ver.effective_month,
            )
        )
        next_ver_no = int(max_ver or source_ver.version_no) + 1
        new_id = uuid4()

        try:
            cloned_formula = FormulaDefinition.model_validate(source_ver.formula_definition).model_copy(
                update={"version": next_ver_no}
            )
        except ValidationError as exc:
            first_msg = exc.errors()[0].get("msg", "公式结构校验未通过") if exc.errors() else "公式结构校验未通过"
            _raise_field_error(
                ("body", "formula_definition"),
                "invalid_formula_definition",
                f"源考核公式定义校验未通过：{first_msg}",
            )
        cloned_hash = compute_definition_hash(cloned_formula)

        if payload.source_file_id is not None:
            await _prevalidate_staged_scheme_file(
                tenant_session,
                source_file_id=payload.source_file_id,
                owner_account_id=actor_account_id,
            )

        new_ver = AssessmentFormulaVersion(
            id=new_id,
            scheme_id=scheme.id,
            effective_month=source_ver.effective_month,
            version_no=next_ver_no,
            status=AssessmentFormulaVersionStatus.PENDING_CONFIRMATION.value,
            source_file_id=payload.source_file_id,
            data_source_id=source_ver.data_source_id,
            formula_definition=cloned_formula.model_dump(mode="json"),
            definition_hash=cloned_hash,
            confirmed_metric_codes=[],
            trial_passed=False,
            trial_passed_hash=None,
            trial_summary=None,
            extraction_error=None,
            row_version=1,
            created_by_employee_id=fresh_ctx.employee_id,
            created_at=now,
            updated_at=now,
        )
        tenant_session.add(new_ver)
        await tenant_session.flush()

        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.ASSESSMENT_FORMULA_REVISION_CREATED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=actor_account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="assessment_formula_version",
            target_id=new_ver.id,
            detail={
                "scheme_id": str(scheme.id),
                "effective_month": new_ver.effective_month,
                "from_version": source_ver.version_no,
                "to_version": new_ver.version_no,
            },
        )
        await tenant_session.flush()

        # 所有业务与数据库校验通过后再执行磁盘文件移动，避免回滚造成磁盘与库状态失步
        if payload.source_file_id is not None:
            await _bind_scheme_source_file(
                tenant_session,
                source_file_id=payload.source_file_id,
                owner_account_id=actor_account_id,
                formula_version_id=new_id,
                tenant_id=fresh_ctx.tenant_id,
                storage_root=storage_root,
                now=now,
            )

        await tenant_session.refresh(new_ver)
        await tenant_session.commit()
        return _serialize_formula_version(new_ver, ())
    except BaseException:
        await _rollback_sessions(tenant_session, platform_session)
        raise


__all__ = [
    "ASSESSMENT_RESULT_EXPORT_DATA_SOURCE",
    "ASSESSMENT_RESULT_EXPORT_SOURCE_KEY",
    "ASSESSMENT_RESULT_EXPORT_TASK_KIND",
    "AssessmentResultExportDataSource",
    "AssessmentRunBusinessFailedError",
    "ResolvedMemberEmployee",
    "build_assessment_result_filter_clause",
    "confirm_formula_metrics",
    "create_assessment_result_export",
    "create_formula_revision",
    "create_formula_version",
    "create_scheme",
    "download_assessment_result_export",
    "execute_assessment_run_task",
    "execute_extract_formula_task",
    "explain_metric_calculation_steps",
    "get_assessment_dashboard",
    "get_assessment_result_detail",
    "get_assessment_result_export",
    "get_assessment_run",
    "get_formula_diff",
    "get_formula_version",
    "get_scheme",
    "get_scheme_collaborators",
    "launch_assessment_run",
    "list_assessment_dashboard_options",
    "list_assessment_result_options",
    "list_assessment_results",
    "list_assessment_run_scheme_options",
    "list_assessment_runs",
    "list_formula_versions",
    "list_schemes",
    "load_scoped_assessment_result_detail",
    "prepare_formula_publish_approval",
    "project_assessment_result_row",
    "publish_formula_execute",
    "request_formula_publish",
    "retry_assessment_result_export",
    "trial_run_formula",
    "trigger_formula_extraction",
    "unlock_formula_after_approval_ended",
    "update_formula_draft",
    "update_scheme",
    "update_scheme_collaborators",
]
