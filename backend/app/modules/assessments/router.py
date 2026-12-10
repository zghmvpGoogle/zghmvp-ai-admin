"""租户考核方案、公式版本、AI 提取、逐条确认、标准答案试算与发布审批路由（单一标签 assessments）。"""

from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Path, Query, status
from fastapi.responses import JSONResponse, Response

from app.auth.field_policy import FieldPolicyLevel
from app.auth.guard import ClockDep, TenantContextDep
from app.auth.permissions import (
    ASSESSMENT_DASHBOARD_READ,
    ASSESSMENT_FORMULA_EDIT,
    ASSESSMENT_FORMULA_PUBLISH_REQUEST,
    ASSESSMENT_RESULT_EXPORT,
    ASSESSMENT_RESULT_READ,
    ASSESSMENT_RUN_EXECUTE,
    ASSESSMENT_SCHEME_MANAGE,
    ASSESSMENT_SCHEME_READ,
)
from app.auth.routes import RouteCategory, route_policy
from app.core.deps import (
    PlatformSessionDep,
    SecretBoxDep,
    SettingsDep,
    TenantReadSession,
    TenantWriteSession,
)
from app.core.errors import ErrorCode, ErrorResponse
from app.core.openapi import contract_examples
from app.modules.assessments import service
from app.modules.assessments.schemas import (
    XLSX_MEDIA_TYPE,
    ApprovalDetail,
    AssessmentCollaboratorItem,
    AssessmentCollaboratorsResponse,
    AssessmentDashboardDepartmentAverage,
    AssessmentDashboardKpiSummary,
    AssessmentDashboardMonthlyTrendPoint,
    AssessmentDashboardOptionsResponse,
    AssessmentDashboardResponse,
    AssessmentDashboardScoreBucket,
    AssessmentEmployeeTrendPoint,
    AssessmentFetchRequiredColumn,
    AssessmentFormulaVersionItem,
    AssessmentFormulaVersionListResponse,
    AssessmentFormulaVersionStatus,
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
    AssessmentResultSortBy,
    AssessmentResultSortOrder,
    AssessmentRunBatchDetail,
    AssessmentRunBatchItem,
    AssessmentRunBatchListResponse,
    AssessmentRunBatchStatus,
    AssessmentRunFetchConfigSnapshot,
    AssessmentRunSchemeOption,
    AssessmentRunSchemeOptionsResponse,
    AssessmentSchemeFetchConfigResponse,
    AssessmentSchemeItem,
    AssessmentSchemeListResponse,
    AssessmentSchemeStatus,
    ConfirmFormulaMetricsRequest,
    CreateAssessmentResultExportRequest,
    CreateAssessmentSchemeRequest,
    CreateFormulaRevisionRequest,
    CreateFormulaVersionRequest,
    ExportJobResponse,
    ExportJobStatus,
    ExportScope,
    FetchPreviewColumn,
    FormulaDiffResponse,
    FormulaMetricDiffItem,
    LaunchAssessmentRunRequest,
    ListAssessmentResultsQuery,
    ListAssessmentRunsQuery,
    ListAssessmentSchemesQuery,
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

router = APIRouter(prefix="/tenant/assessments", tags=["assessments"])

_SAMPLE_SCHEME_ID = UUID("00000000-0000-4000-8000-000000000951")
_SAMPLE_DEPT_ID = UUID("00000000-0000-4000-8000-000000000952")
_SAMPLE_EMP_ID = UUID("00000000-0000-4000-8000-000000000953")
_SAMPLE_VER_ID = UUID("00000000-0000-4000-8000-000000000954")
_SAMPLE_OP_ID = UUID("00000000-0000-4000-8000-000000000955")
_SAMPLE_DS_ID = UUID("00000000-0000-4000-8000-000000000959")
_SAMPLE_BATCH_ID = UUID("00000000-0000-4000-8000-000000000960")
_SAMPLE_RESULT_ID = UUID("00000000-0000-4000-8000-000000000962")
_SAMPLE_TS = datetime(2026, 12, 11, 10, 0, 0, tzinfo=UTC)
_SAMPLE_HASH = "a" * 64

_SAMPLE_SCHEME = AssessmentSchemeItem(
    id=_SAMPLE_SCHEME_ID,
    code="sales_monthly",
    name="销售部月度绩效考核方案",
    description="覆盖华东与华南销售团队月度销售额、回款占比与质量缺陷综合考核",
    department_id=_SAMPLE_DEPT_ID,
    owner_employee_id=_SAMPLE_EMP_ID,
    default_data_source_id=None,
    status=AssessmentSchemeStatus.ACTIVE,
    version=1,
    can_edit=True,
    created_at=_SAMPLE_TS,
    updated_at=_SAMPLE_TS,
)
_SCHEME_LIST_EXAMPLE = AssessmentSchemeListResponse(items=[_SAMPLE_SCHEME], total=1, page=1, page_size=20)
_COLLAB_EXAMPLE = AssessmentCollaboratorsResponse(
    scheme_id=_SAMPLE_SCHEME_ID,
    collaborators_version=2,
    grants=[
        AssessmentCollaboratorItem(
            id=UUID("00000000-0000-4000-8000-000000000956"),
            grantee_type="employee",  # type: ignore[arg-type]
            grantee_id=_SAMPLE_EMP_ID,
            grantee_name="张敏",
            include_descendants=False,
            access_level="edit",  # type: ignore[arg-type]
            granted_by_employee_id=_SAMPLE_EMP_ID,
            granted_at=_SAMPLE_TS,
        )
    ],
)
_SAMPLE_VERSION = AssessmentFormulaVersionItem(
    id=_SAMPLE_VER_ID,
    scheme_id=_SAMPLE_SCHEME_ID,
    effective_month="2026-12",
    version_no=1,
    status=AssessmentFormulaVersionStatus.PENDING_CONFIRMATION,
    source_file_id=None,
    data_source_id=None,
    formula_definition=None,
    definition_hash=_SAMPLE_HASH,
    confirmed_metric_codes=[],
    metric_confirmations=[],
    all_metrics_confirmed=False,
    trial_passed=False,
    trial_passed_hash=None,
    trial_summary=None,
    extraction_error=None,
    published_at=None,
    published_by_name=None,
    published_approval_id=None,
    pending_approval_id=None,
    row_version=1,
    created_by_employee_id=_SAMPLE_EMP_ID,
    created_at=_SAMPLE_TS,
    updated_at=_SAMPLE_TS,
)
_VERSION_LIST_EXAMPLE = AssessmentFormulaVersionListResponse(
    scheme_id=_SAMPLE_SCHEME_ID,
    items=[_SAMPLE_VERSION],
    total=1,
)
_EXTRACT_EXAMPLE = TriggerFormulaExtractionResponse(
    formula_version_id=_SAMPLE_VER_ID,
    status=AssessmentFormulaVersionStatus.EXTRACTING,
    task_business_op_id=_SAMPLE_OP_ID,
    row_version=2,
)
_DIFF_EXAMPLE = FormulaDiffResponse(
    formula_version_id=_SAMPLE_VER_ID,
    effective_month="2026-12",
    baseline_version_id=None,
    baseline_effective_month=None,
    baseline_version_no=None,
    added_count=1,
    removed_count=0,
    modified_count=0,
    unchanged_count=0,
    items=[
        FormulaMetricDiffItem(
            metric_code="sales_achievement",
            metric_name="销售业绩达成率",
            change_type="added",
            changed_fields=[],
        )
    ],
)
_TRIAL_EXAMPLE = TrialRunFormulaResponse(
    formula_version_id=_SAMPLE_VER_ID,
    definition_hash=_SAMPLE_HASH,
    all_metrics_confirmed=True,
    all_expectations_passed=True,
    trial_passed=True,
    status=AssessmentFormulaVersionStatus.READY_FOR_APPROVAL,
    row_version=3,
    tolerance=0.01,
    comparisons=[
        TrialRunEmployeeComparison(
            employee_no="E001",
            department_code="SALES",
            expected_total_score=100.0,
            actual_total_score=100.0,
            total_passed=True,
            total_delta=0.0,
            metrics=[
                TrialRunMetricComparison(
                    metric_code="sales_achievement",
                    metric_name="销售业绩达成率",
                    expected_final_score=100.0,
                    actual_final_score=100.0,
                    passed=True,
                    delta=0.0,
                )
            ],
            passed=True,
        )
    ],
    run_result={  # type: ignore[arg-type]
        "formula_code": "sales_monthly",
        "formula_version": 1,
        "effective_month": "2026-12",
        "snapshot_sha256": _SAMPLE_HASH,
        "row_count": 1,
        "records": [
            {
                "employee_no": "E001",
                "department_code": "SALES",
                "total_score": 100.0,
                "overall_rank": 1,
                "department_rank": 1,
                "metrics": [
                    {
                        "metric_code": "sales_achievement",
                        "metric_name": "销售业绩达成率",
                        "raw_values": {"sales_actual": 100.0, "sales_target": 100.0},
                        "achievement_rate": 1.0,
                        "unclamped_score": 100.0,
                        "final_metric_score": 100.0,
                        "weight": 1.0,
                        "weighted_score": 100.0,
                    }
                ],
            }
        ],
    },
)
_APPROVAL_EXAMPLE = ApprovalDetail(
    approval_id=UUID("00000000-0000-4000-8000-000000000957"),
    scope="tenant",  # type: ignore[arg-type]
    action="publish_assessment_formula",  # type: ignore[arg-type]
    mode="tenant_dual",  # type: ignore[arg-type]
    status="pending",  # type: ignore[arg-type]
    tenant_id=UUID("00000000-0000-4000-8000-000000000958"),
    tenant_code="acme",
    tenant_name="示例租户",
    target_key=f"00000000-0000-4000-8000-000000000958:{_SAMPLE_VER_ID}",
    target_snapshot={
        "formula_version_id": str(_SAMPLE_VER_ID),
        "scheme_code": "sales_monthly",
        "scheme_name": "销售部月度绩效考核方案",
        "effective_month": "2026-12",
        "version_no": 1,
        "definition_hash": _SAMPLE_HASH,
    },
    initiator={"account_id": _SAMPLE_EMP_ID, "username": "admin1", "display_name": "张敏"},  # type: ignore[arg-type]
    created_at=_SAMPLE_TS,
    expires_at=_SAMPLE_TS,
    can_approve=False,
    cannot_approve_reason="same_account",
    export_download=None,
    reason="12 月考核公式已逐条确认并通过标准答案样本试算，申请双人审批发布",
    payload={
        "formula_version_id": str(_SAMPLE_VER_ID),
        "scheme_id": str(_SAMPLE_SCHEME_ID),
        "expected_definition_hash": _SAMPLE_HASH,
    },
    decided_by=None,
    decided_at=None,
    decision_channel=None,
    decision_comment=None,
    cli_operator=None,
    cli_os_user=None,
    cli_hostname=None,
    executed_at=None,
    execution_result=None,
    failure_reason=None,
    version=1,
)
_NOT_FOUND_EXAMPLE = ErrorResponse(code=ErrorCode.NOT_FOUND, message="考核方案或公式版本不存在", detail=None)
_FORBIDDEN_EXAMPLE = ErrorResponse(
    code=ErrorCode.PERMISSION_DENIED,
    message="当前账号无权执行该考核方案或公式操作",
    detail=None,
)
_STATE_CONFLICT_EXAMPLE = ErrorResponse(
    code=ErrorCode.ASSESSMENT_STATE_CONFLICT,
    message="已发布的考核公式版本已永久锁定，不可修改；请新建修订版本",
    detail={"status": "published", "reason": "published_immutable"},
)
_COLLAB_VERSION_CONFLICT_EXAMPLE = ErrorResponse(
    code=ErrorCode.OBJECT_VERSION_CONFLICT,
    message="协作者清单已被他人修改，请刷新后重试",
    detail={"current_version": 3},
)
_FETCH_CONFIG_EXAMPLE = AssessmentSchemeFetchConfigResponse(
    scheme_id=_SAMPLE_SCHEME_ID,
    configured=True,
    data_source_id=_SAMPLE_DS_ID,
    effective_data_source_id=_SAMPLE_DS_ID,
    data_source_code="sales_dw",
    data_source_name="销售业绩只读库",
    fetch_sql=(
        "SELECT employee_no, department_code, sales_actual, sales_target "
        "FROM monthly_sales WHERE effective_month = $effective_month ORDER BY employee_no ASC"
    ),
    month_parameter_name="$effective_month",
    scheme_version=2,
    can_edit=True,
    updated_at=_SAMPLE_TS,
    updated_by_employee_id=_SAMPLE_EMP_ID,
    latest_published_formula_version_id=_SAMPLE_VER_ID,
    latest_published_effective_month="2026-10",
    latest_published_version_no=1,
    key_column="employee_no",
    required_columns=[
        AssessmentFetchRequiredColumn(
            column_name="employee_no",
            label="员工工号",
            data_type="string",
            is_key_column=True,
        ),
        AssessmentFetchRequiredColumn(
            column_name="sales_actual",
            label="实际销售额",
            data_type="float",
            is_key_column=False,
        ),
    ],
)
_FETCH_PREVIEW_EXAMPLE = PreviewAssessmentFetchResponse(
    scheme_id=_SAMPLE_SCHEME_ID,
    data_source_id=_SAMPLE_DS_ID,
    effective_month="2026-10",
    columns=[
        FetchPreviewColumn(name="employee_no", data_type="String"),
        FetchPreviewColumn(name="department_code", data_type="String"),
        FetchPreviewColumn(name="sales_actual", data_type="Float64"),
        FetchPreviewColumn(name="sales_target", data_type="Float64"),
    ],
    rows=[
        {
            "employee_no": "E101",
            "department_code": "SALES_NORTH",
            "sales_actual": 125000.0,
            "sales_target": 100000.0,
        }
    ],
    returned_row_count=1,
    limit=50,
    truncated=False,
    elapsed_ms=28,
    key_column="employee_no",
    checked_formula_version_id=_SAMPLE_VER_ID,
    checked_formula_effective_month="2026-10",
    checked_formula_version_no=1,
    required_columns=["employee_no", "department_code", "sales_actual", "sales_target"],
)
_FETCH_VALIDATION_ERROR_EXAMPLE = ErrorResponse(
    code=ErrorCode.VALIDATION_FAILED,
    message="取数结果缺少必填列（依据已发布公式 2026-10 v1）：「回款金额（collected_amount）」",
    detail={
        "reason": "missing_required_columns",
        "key_column": "employee_no",
        "missing_key_column": False,
        "missing_columns": ["collected_amount"],
        "returned_columns": ["employee_no", "department_code", "sales_actual", "sales_target"],
        "formula_version_id": str(_SAMPLE_VER_ID),
        "fields": [
            {
                "loc": ["body", "fetch_sql"],
                "code": "missing_required_columns",
                "message": "取数结果缺少必填列（依据已发布公式 2026-10 v1）：「回款金额（collected_amount）」",
            }
        ],
    },
)
_RUN_SCHEME_OPTIONS_EXAMPLE = AssessmentRunSchemeOptionsResponse(
    items=[
        AssessmentRunSchemeOption(
            id=_SAMPLE_SCHEME_ID,
            code="sales_monthly",
            name="销售部月度绩效考核方案",
            status=AssessmentSchemeStatus.ACTIVE,
            fetch_configured=True,
            latest_published_effective_month="2026-10",
            latest_published_version_no=1,
        )
    ]
)
_SAMPLE_RUN_BATCH_ITEM = AssessmentRunBatchItem(
    id=_SAMPLE_BATCH_ID,
    scheme_id=_SAMPLE_SCHEME_ID,
    scheme_code="sales_monthly",
    scheme_name="销售部月度绩效考核方案",
    assessment_month="2026-12",
    formula_version_id=_SAMPLE_VER_ID,
    formula_effective_month="2026-10",
    formula_version_no=1,
    status=AssessmentRunBatchStatus.SUCCEEDED,
    is_current=False,
    input_row_count=36,
    input_snapshot_sha256=_SAMPLE_HASH,
    issue_count=0,
    error_message=None,
    stage_timings_ms={"fetching": 120, "validating": 45, "calculating": 38, "total": 203},
    initiated_by_employee_id=_SAMPLE_EMP_ID,
    initiator_name="张敏",
    task_business_op_id=_SAMPLE_OP_ID,
    progress_current=4,
    progress_total=4,
    stage_label="计算完成",
    started_at=_SAMPLE_TS,
    completed_at=_SAMPLE_TS,
    created_at=_SAMPLE_TS,
    updated_at=_SAMPLE_TS,
)
_SAMPLE_RUN_BATCH_DETAIL = AssessmentRunBatchDetail(
    **_SAMPLE_RUN_BATCH_ITEM.model_dump(),
    fetch_config_snapshot=AssessmentRunFetchConfigSnapshot(
        data_source_id=_SAMPLE_DS_ID,
        data_source_code="sales_dw",
        data_source_name="销售业绩只读库",
        fetch_sql=(
            "SELECT employee_no, department_code, sales_actual, sales_target "
            "FROM monthly_sales WHERE effective_month = $effective_month ORDER BY employee_no ASC"
        ),
        fetch_sql_sha256=_SAMPLE_HASH,
    ),
    input_snapshot_storage_key=(
        "tenants/00000000-0000-4000-8000-000000000958/business_attachment/2026/12/00000000-0000-4000-8000-000000000961"
    ),
    validation_issues=[],
)
_RUN_LIST_EXAMPLE = AssessmentRunBatchListResponse(
    items=[_SAMPLE_RUN_BATCH_ITEM],
    total=1,
    page=1,
    page_size=20,
)
_RUN_CONFLICT_EXAMPLE = ErrorResponse(
    code=ErrorCode.ASSESSMENT_STATE_CONFLICT,
    message="方案「销售部月度绩效考核方案」在 2026-12 已有进行中的计算批次，请等待当前批次完成后再试",
    detail={"reason": "run_already_in_progress", "existing_batch_id": str(_SAMPLE_BATCH_ID)},
)
_SAMPLE_RESULT_BATCH_SUMMARY = AssessmentResultBatchSummary(
    id=_SAMPLE_BATCH_ID,
    scheme_id=_SAMPLE_SCHEME_ID,
    scheme_code="sales_monthly",
    scheme_name="销售部月度绩效考核方案",
    assessment_month="2026-12",
    formula_version_id=_SAMPLE_VER_ID,
    formula_effective_month="2026-12",
    formula_version_no=1,
    is_current=True,
    completed_at=_SAMPLE_TS,
    created_at=_SAMPLE_TS,
)
_SAMPLE_RESULT_ITEM = AssessmentResultItem(
    id=_SAMPLE_RESULT_ID,
    batch_id=_SAMPLE_BATCH_ID,
    is_current_batch=True,
    scheme_id=_SAMPLE_SCHEME_ID,
    scheme_code="sales_monthly",
    scheme_name="销售部月度绩效考核方案",
    assessment_month="2026-12",
    formula_version_id=_SAMPLE_VER_ID,
    formula_effective_month="2026-12",
    formula_version_no=1,
    employee_id=_SAMPLE_EMP_ID,
    employee_no="E101",
    employee_name="张敏",
    employee_phone="138****8001",
    employee_phone_level=FieldPolicyLevel.MASK,
    department_id=_SAMPLE_DEPT_ID,
    department_name="销售一部",
    total_score=109.0,
    rank=1,
    department_rank=1,
    metric_count=2,
    metric_summaries=[
        AssessmentResultMetricSummary(
            metric_code="sales_achievement",
            metric_name="销售业绩达成",
            final_metric_score=115.0,
            weight=0.6,
            weighted_score=69.0,
        ),
        AssessmentResultMetricSummary(
            metric_code="collection_ratio",
            metric_name="回款占比得分",
            final_metric_score=100.0,
            weight=0.4,
            weighted_score=40.0,
        ),
    ],
    recent_trend=[
        AssessmentEmployeeTrendPoint(assessment_month="2026-07", total_score=94.5),
        AssessmentEmployeeTrendPoint(assessment_month="2026-08", total_score=97.0),
        AssessmentEmployeeTrendPoint(assessment_month="2026-09", total_score=99.2),
        AssessmentEmployeeTrendPoint(assessment_month="2026-10", total_score=102.5),
        AssessmentEmployeeTrendPoint(assessment_month="2026-11", total_score=105.0),
        AssessmentEmployeeTrendPoint(assessment_month="2026-12", total_score=109.0),
    ],
    calculated_at=_SAMPLE_TS,
)
_RESULT_LIST_EXAMPLE = AssessmentResultListResponse(
    items=[_SAMPLE_RESULT_ITEM],
    total=1,
    page=1,
    page_size=20,
    active_batch=_SAMPLE_RESULT_BATCH_SUMMARY,
)
_RESULT_OPTIONS_EXAMPLE = AssessmentResultOptionsResponse(
    schemes=[
        AssessmentResultSchemeOption(
            id=_SAMPLE_SCHEME_ID,
            code="sales_monthly",
            name="销售部月度绩效考核方案",
        )
    ],
    months=["2026-12"],
    batches=[
        AssessmentResultBatchOption(
            id=_SAMPLE_BATCH_ID,
            scheme_id=_SAMPLE_SCHEME_ID,
            scheme_code="sales_monthly",
            scheme_name="销售部月度绩效考核方案",
            assessment_month="2026-12",
            formula_version_id=_SAMPLE_VER_ID,
            formula_effective_month="2026-12",
            formula_version_no=1,
            is_current=True,
            visible_row_count=1,
            completed_at=_SAMPLE_TS,
            created_at=_SAMPLE_TS,
        )
    ],
    departments=[
        AssessmentResultDepartmentOption(
            department_id=_SAMPLE_DEPT_ID,
            department_name="销售一部",
        )
    ],
)
_RESULT_RANGE_ERROR_EXAMPLE = ErrorResponse(
    code=ErrorCode.VALIDATION_FAILED,
    message="最低分不能大于最高分",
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
_RESULT_NOT_FOUND_EXAMPLE = ErrorResponse(
    code=ErrorCode.NOT_FOUND,
    message="考核结果不存在",
    detail=None,
)
_RESULT_DETAIL_EXAMPLE = AssessmentResultDetail(
    id=_SAMPLE_RESULT_ID,
    batch_id=_SAMPLE_BATCH_ID,
    is_current_batch=True,
    scheme_id=_SAMPLE_SCHEME_ID,
    scheme_code="sales_monthly",
    scheme_name="销售部月度绩效考核方案",
    assessment_month="2026-12",
    employee_id=_SAMPLE_EMP_ID,
    employee_no="E101",
    employee_name="张敏",
    employee_phone="138****8001",
    employee_phone_level=FieldPolicyLevel.MASK,
    department_id=_SAMPLE_DEPT_ID,
    department_name="销售一部",
    total_score=109.0,
    rank=1,
    department_rank=1,
    calculated_at=_SAMPLE_TS,
    batch_completed_at=_SAMPLE_TS,
    formula_version=AssessmentResultFormulaVersionInfo(
        formula_version_id=_SAMPLE_VER_ID,
        version_no=1,
        effective_month="2026-12",
        published_at=_SAMPLE_TS,
        formula_sha256=_SAMPLE_HASH,
        formula_name="销售部月度绩效考核公式",
        precision_scale=2,
        normalize_weights=False,
        min_total_score=0.0,
        max_total_score=120.0,
    ),
    input_snapshot=AssessmentResultInputSnapshotInfo(
        input_snapshot_storage_key=(
            "tenants/00000000-0000-4000-8000-000000000958/business_attachment/2026/12/00000000-0000-4000-8000-000000000961"
        ),
        input_snapshot_sha256=_SAMPLE_HASH,
        input_row_count=36,
    ),
    metrics=[
        AssessmentResultMetricDetail(
            metric_code="sales_achievement",
            metric_name="销售业绩达成",
            raw_values={"sales_actual": 125000.0, "sales_target": 100000.0, "bonus_points": 5.0},
            raw_inputs=[
                AssessmentResultRawInputValue(column_name="sales_actual", label="实际销售额", value=125000.0),
                AssessmentResultRawInputValue(column_name="sales_target", label="目标销售额", value=100000.0),
                AssessmentResultRawInputValue(column_name="bonus_points", label="奖惩加减分", value=5.0),
            ],
            achievement_rate=1.25,
            unclamped_score=115.0,
            final_metric_score=115.0,
            weight=0.6,
            weighted_score=69.0,
            source_excerpt=(
                "按实际销售额与目标销售额之比线性插值打分，叠加奖惩加减分后保底 0 分、封顶 120 分，权重 60%。"
            ),
            calculation_steps=[
                AssessmentResultCalculationStep(
                    step_no=1,
                    op="achievement_rate",
                    op_label="达成率计算",
                    description="正向指标达成率：实际销售额（125,000）÷ 目标销售额（100,000）= 1.25（125%）",
                    input_value=None,
                    output_value=1.25,
                ),
                AssessmentResultCalculationStep(
                    step_no=2,
                    op="piecewise_score",
                    op_label="分段线性插值",
                    description="命中分段区间 [1, 1.5]（线性插值 100–120 分），输入值 1.25 插值计算得 110 分",
                    input_value=1.25,
                    output_value=110.0,
                ),
                AssessmentResultCalculationStep(
                    step_no=3,
                    op="adjustment",
                    op_label="加减分调整",
                    description="在当前得分 110 基础上叠加「奖惩加减分」（+5），调整后得 115 分",
                    input_value=110.0,
                    output_value=115.0,
                ),
                AssessmentResultCalculationStep(
                    step_no=4,
                    op="cap_floor",
                    op_label="封顶保底裁剪",
                    description=(
                        "应用封顶保底规则（保底 0 分、封顶 120 分）：当前得分 115 在允许范围内，保持 115 分不变"
                    ),
                    input_value=115.0,
                    output_value=115.0,
                ),
            ],
        )
    ],
)
_DASHBOARD_OPTIONS_EXAMPLE = AssessmentDashboardOptionsResponse(
    schemes=[
        AssessmentResultSchemeOption(
            id=_SAMPLE_SCHEME_ID,
            code="sales_monthly",
            name="销售部月度绩效考核方案",
        )
    ],
    months=["2026-12", "2026-11"],
    default_scheme_id=_SAMPLE_SCHEME_ID,
    default_month="2026-12",
)
_DASHBOARD_EXAMPLE = AssessmentDashboardResponse(
    has_data=True,
    scheme_id=_SAMPLE_SCHEME_ID,
    scheme_code="sales_monthly",
    scheme_name="销售部月度绩效考核方案",
    assessment_month="2026-12",
    batch=_SAMPLE_RESULT_BATCH_SUMMARY,
    kpi=AssessmentDashboardKpiSummary(
        participant_count=24,
        avg_score=86.45,
        median_score=87.2,
        max_score=109.0,
        min_score=58.5,
        previous_month="2026-11",
        previous_participant_count=22,
        participant_count_delta=2,
        previous_avg_score=83.1,
        avg_score_delta=3.35,
        previous_median_score=84.0,
        median_score_delta=3.2,
        previous_max_score=104.0,
        max_score_delta=5.0,
        previous_min_score=56.0,
        min_score_delta=2.5,
    ),
    score_distribution=[
        AssessmentDashboardScoreBucket(
            key="lt_10", label="10 分以下", min_score=None, max_score=10.0, count=0, ratio=0.0
        ),
        AssessmentDashboardScoreBucket(
            key="10_19", label="10–19 分", min_score=10.0, max_score=20.0, count=0, ratio=0.0
        ),
        AssessmentDashboardScoreBucket(
            key="20_29", label="20–29 分", min_score=20.0, max_score=30.0, count=0, ratio=0.0
        ),
        AssessmentDashboardScoreBucket(
            key="30_39", label="30–39 分", min_score=30.0, max_score=40.0, count=0, ratio=0.0
        ),
        AssessmentDashboardScoreBucket(
            key="40_49", label="40–49 分", min_score=40.0, max_score=50.0, count=0, ratio=0.0
        ),
        AssessmentDashboardScoreBucket(
            key="50_59", label="50–59 分", min_score=50.0, max_score=60.0, count=1, ratio=0.0417
        ),
        AssessmentDashboardScoreBucket(
            key="60_69", label="60–69 分", min_score=60.0, max_score=70.0, count=2, ratio=0.0833
        ),
        AssessmentDashboardScoreBucket(
            key="70_79", label="70–79 分", min_score=70.0, max_score=80.0, count=4, ratio=0.1667
        ),
        AssessmentDashboardScoreBucket(
            key="80_89", label="80–89 分", min_score=80.0, max_score=90.0, count=9, ratio=0.375
        ),
        AssessmentDashboardScoreBucket(
            key="90_100", label="90–100 分", min_score=90.0, max_score=100.0, count=6, ratio=0.25
        ),
        AssessmentDashboardScoreBucket(
            key="gt_100", label="100 分以上", min_score=100.0, max_score=None, count=2, ratio=0.0833
        ),
    ],
    department_averages=[
        AssessmentDashboardDepartmentAverage(
            department_id=_SAMPLE_DEPT_ID,
            department_name="销售一部",
            participant_count=12,
            avg_score=90.15,
            max_score=109.0,
            min_score=72.0,
        )
    ],
    monthly_trend=[
        AssessmentDashboardMonthlyTrendPoint(
            assessment_month="2026-11",
            avg_score=83.1,
            median_score=84.0,
            participant_count=22,
        ),
        AssessmentDashboardMonthlyTrendPoint(
            assessment_month="2026-12",
            avg_score=86.45,
            median_score=87.2,
            participant_count=24,
        ),
    ],
)


@router.get(
    "/schemes",
    operation_id="listAssessmentSchemes",
    summary="分页查询授权可见的考核方案列表",
    openapi_extra=route_policy(RouteCategory.TENANT, ASSESSMENT_SCHEME_READ),
    responses=contract_examples(_SCHEME_LIST_EXAMPLE),
)
async def list_assessment_schemes(
    ctx: TenantContextDep,
    tenant_session: TenantReadSession,
    keyword: Annotated[str | None, Query(max_length=64, description="按方案编码或名称模糊检索")] = None,
    status_filter: Annotated[
        AssessmentSchemeStatus | None,
        Query(alias="status", description="状态筛选：active / archived"),
    ] = None,
    department_id: Annotated[UUID | None, Query(description="按归属部门编号筛选")] = None,
    page: int = Query(default=1, ge=1, description="页码"),
    page_size: int = Query(default=20, ge=1, le=200, description="每页条数"),
) -> AssessmentSchemeListResponse:
    return await service.list_schemes(
        ctx,
        tenant_session,
        ListAssessmentSchemesQuery(
            keyword=keyword,
            status=status_filter,
            department_id=department_id,
            page=page,
            page_size=page_size,
        ),
    )


@router.post(
    "/schemes",
    operation_id="createAssessmentScheme",
    summary="新建租户考核方案",
    status_code=status.HTTP_201_CREATED,
    openapi_extra=route_policy(RouteCategory.TENANT, ASSESSMENT_SCHEME_MANAGE),
    responses=contract_examples(
        _SAMPLE_SCHEME,
        status_code=status.HTTP_201_CREATED,
        errors={403: _FORBIDDEN_EXAMPLE},
    ),
)
async def create_assessment_scheme(
    payload: CreateAssessmentSchemeRequest,
    ctx: TenantContextDep,
    tenant_session: TenantWriteSession,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
) -> AssessmentSchemeItem:
    return await service.create_scheme(ctx, tenant_session, platform_session, payload=payload, clock=clock)


@router.get(
    "/schemes/{scheme_id}",
    operation_id="getAssessmentScheme",
    summary="查看单个考核方案详情",
    openapi_extra=route_policy(RouteCategory.TENANT, ASSESSMENT_SCHEME_READ),
    responses=contract_examples(_SAMPLE_SCHEME, errors={404: _NOT_FOUND_EXAMPLE}),
)
async def get_assessment_scheme(
    scheme_id: Annotated[UUID, Path(description="考核方案编号")],
    ctx: TenantContextDep,
    tenant_session: TenantReadSession,
) -> AssessmentSchemeItem:
    return await service.get_scheme(ctx, tenant_session, scheme_id=scheme_id)


@router.patch(
    "/schemes/{scheme_id}",
    operation_id="updateAssessmentScheme",
    summary="编辑考核方案基本信息（乐观锁）",
    openapi_extra=route_policy(RouteCategory.TENANT, ASSESSMENT_SCHEME_MANAGE),
    responses=contract_examples(
        _SAMPLE_SCHEME,
        errors={403: _FORBIDDEN_EXAMPLE, 404: _NOT_FOUND_EXAMPLE, 409: _STATE_CONFLICT_EXAMPLE},
    ),
)
async def update_assessment_scheme(
    scheme_id: Annotated[UUID, Path(description="考核方案编号")],
    payload: UpdateAssessmentSchemeRequest,
    ctx: TenantContextDep,
    tenant_session: TenantWriteSession,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
) -> AssessmentSchemeItem:
    return await service.update_scheme(
        ctx,
        tenant_session,
        platform_session,
        scheme_id=scheme_id,
        payload=payload,
        clock=clock,
    )


@router.get(
    "/schemes/{scheme_id}/collaborators",
    operation_id="listAssessmentSchemeCollaborators",
    summary="查看考核方案对象级协作者授权清单",
    openapi_extra=route_policy(RouteCategory.TENANT, ASSESSMENT_SCHEME_READ),
    responses=contract_examples(_COLLAB_EXAMPLE, errors={404: _NOT_FOUND_EXAMPLE}),
)
async def list_assessment_scheme_collaborators(
    scheme_id: Annotated[UUID, Path(description="考核方案编号")],
    ctx: TenantContextDep,
    tenant_session: TenantReadSession,
) -> AssessmentCollaboratorsResponse:
    return await service.get_scheme_collaborators(ctx, tenant_session, scheme_id=scheme_id)


@router.put(
    "/schemes/{scheme_id}/collaborators",
    operation_id="updateAssessmentSchemeCollaborators",
    summary="整体更新考核方案对象级协作者授权（只读/可编辑，按协作者清单版本号乐观锁）",
    openapi_extra=route_policy(RouteCategory.TENANT, ASSESSMENT_SCHEME_MANAGE),
    responses=contract_examples(
        _COLLAB_EXAMPLE,
        errors={403: _FORBIDDEN_EXAMPLE, 404: _NOT_FOUND_EXAMPLE, 409: _COLLAB_VERSION_CONFLICT_EXAMPLE},
    ),
)
async def update_assessment_scheme_collaborators(
    scheme_id: Annotated[UUID, Path(description="考核方案编号")],
    payload: UpdateAssessmentCollaboratorsRequest,
    ctx: TenantContextDep,
    tenant_session: TenantWriteSession,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
) -> AssessmentCollaboratorsResponse:
    return await service.update_scheme_collaborators(
        ctx,
        tenant_session,
        platform_session,
        scheme_id=scheme_id,
        payload=payload,
        clock=clock,
    )


@router.get(
    "/schemes/{scheme_id}/fetch-config",
    operation_id="getAssessmentSchemeFetchConfig",
    summary="查看考核方案级取数配置与公式必填列提示",
    openapi_extra=route_policy(RouteCategory.TENANT, ASSESSMENT_SCHEME_READ),
    responses=contract_examples(_FETCH_CONFIG_EXAMPLE, errors={404: _NOT_FOUND_EXAMPLE}),
)
async def get_assessment_scheme_fetch_config(
    scheme_id: Annotated[UUID, Path(description="考核方案编号")],
    ctx: TenantContextDep,
    tenant_session: TenantReadSession,
) -> AssessmentSchemeFetchConfigResponse:
    return await service.get_scheme_fetch_config(ctx, tenant_session, scheme_id=scheme_id)


@router.put(
    "/schemes/{scheme_id}/fetch-config",
    operation_id="updateAssessmentSchemeFetchConfig",
    summary="保存或更新考核方案级取数配置（只读 SQL 校验、乐观锁与审计）",
    openapi_extra=route_policy(RouteCategory.TENANT, ASSESSMENT_SCHEME_MANAGE),
    responses=contract_examples(
        _FETCH_CONFIG_EXAMPLE,
        errors={
            403: _FORBIDDEN_EXAMPLE,
            404: _NOT_FOUND_EXAMPLE,
            409: _STATE_CONFLICT_EXAMPLE,
            422: _FETCH_VALIDATION_ERROR_EXAMPLE,
        },
    ),
)
async def update_assessment_scheme_fetch_config(
    scheme_id: Annotated[UUID, Path(description="考核方案编号")],
    payload: UpdateAssessmentSchemeFetchConfigRequest,
    ctx: TenantContextDep,
    tenant_session: TenantWriteSession,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
) -> AssessmentSchemeFetchConfigResponse:
    return await service.update_scheme_fetch_config(
        ctx,
        tenant_session,
        platform_session,
        scheme_id=scheme_id,
        payload=payload,
        clock=clock,
    )


@router.post(
    "/schemes/{scheme_id}/fetch-preview",
    operation_id="previewAssessmentSchemeFetch",
    summary="按月份执行考核方案只读取数预览（限行、限时并校验必填列）",
    openapi_extra=route_policy(RouteCategory.TENANT, ASSESSMENT_SCHEME_MANAGE),
    responses=contract_examples(
        _FETCH_PREVIEW_EXAMPLE,
        errors={
            403: _FORBIDDEN_EXAMPLE,
            404: _NOT_FOUND_EXAMPLE,
            422: _FETCH_VALIDATION_ERROR_EXAMPLE,
        },
    ),
)
async def preview_assessment_scheme_fetch(
    scheme_id: Annotated[UUID, Path(description="考核方案编号")],
    payload: PreviewAssessmentFetchRequest,
    ctx: TenantContextDep,
    tenant_session: TenantReadSession,
    secret_box: SecretBoxDep,
    settings: SettingsDep,
) -> PreviewAssessmentFetchResponse:
    return await service.preview_scheme_fetch(
        ctx,
        tenant_session,
        scheme_id=scheme_id,
        payload=payload,
        secret_box=secret_box,
        settings=settings,
    )


@router.get(
    "/schemes/{scheme_id}/versions",
    operation_id="listAssessmentFormulaVersions",
    summary="查询考核方案下的月度公式版本清单",
    openapi_extra=route_policy(RouteCategory.TENANT, ASSESSMENT_SCHEME_READ),
    responses=contract_examples(_VERSION_LIST_EXAMPLE, errors={404: _NOT_FOUND_EXAMPLE}),
)
async def list_assessment_formula_versions(
    scheme_id: Annotated[UUID, Path(description="考核方案编号")],
    ctx: TenantContextDep,
    tenant_session: TenantReadSession,
    platform_session: PlatformSessionDep,
    effective_month: Annotated[str | None, Query(max_length=7, description="按生效月份 YYYY-MM 筛选")] = None,
) -> AssessmentFormulaVersionListResponse:
    return await service.list_formula_versions(
        ctx,
        tenant_session,
        scheme_id=scheme_id,
        effective_month=effective_month,
        platform_session=platform_session,
    )


@router.post(
    "/schemes/{scheme_id}/versions",
    operation_id="createAssessmentFormulaVersion",
    summary="新建月度考核公式版本（可选绑定暂存方案文档或初始公式）",
    status_code=status.HTTP_201_CREATED,
    openapi_extra=route_policy(RouteCategory.TENANT, ASSESSMENT_FORMULA_EDIT),
    responses=contract_examples(
        _SAMPLE_VERSION,
        status_code=status.HTTP_201_CREATED,
        errors={403: _FORBIDDEN_EXAMPLE, 404: _NOT_FOUND_EXAMPLE},
    ),
)
async def create_assessment_formula_version(
    scheme_id: Annotated[UUID, Path(description="考核方案编号")],
    payload: CreateFormulaVersionRequest,
    ctx: TenantContextDep,
    tenant_session: TenantWriteSession,
    platform_session: PlatformSessionDep,
    settings: SettingsDep,
    clock: ClockDep,
) -> AssessmentFormulaVersionItem:
    return await service.create_formula_version(
        ctx,
        tenant_session,
        platform_session,
        scheme_id=scheme_id,
        payload=payload,
        storage_root=settings.file_storage_root,
        clock=clock,
    )


@router.get(
    "/schemes/{scheme_id}/versions/{version_id}",
    operation_id="getAssessmentFormulaVersion",
    summary="查看单个考核公式版本详情与指标确认状态",
    openapi_extra=route_policy(RouteCategory.TENANT, ASSESSMENT_SCHEME_READ),
    responses=contract_examples(_SAMPLE_VERSION, errors={404: _NOT_FOUND_EXAMPLE}),
)
async def get_assessment_formula_version(
    scheme_id: Annotated[UUID, Path(description="考核方案编号")],
    version_id: Annotated[UUID, Path(description="公式版本编号")],
    ctx: TenantContextDep,
    tenant_session: TenantReadSession,
    platform_session: PlatformSessionDep,
) -> AssessmentFormulaVersionItem:
    return await service.get_formula_version(
        ctx,
        tenant_session,
        scheme_id=scheme_id,
        version_id=version_id,
        platform_session=platform_session,
    )


@router.post(
    "/schemes/{scheme_id}/versions/{version_id}/extract",
    operation_id="triggerAssessmentFormulaExtraction",
    summary="绑定考核方案文档并投递 AI 结构化公式提取异步任务",
    status_code=status.HTTP_202_ACCEPTED,
    openapi_extra=route_policy(RouteCategory.TENANT, ASSESSMENT_FORMULA_EDIT),
    responses=contract_examples(
        _EXTRACT_EXAMPLE,
        status_code=status.HTTP_202_ACCEPTED,
        errors={403: _FORBIDDEN_EXAMPLE, 404: _NOT_FOUND_EXAMPLE, 409: _STATE_CONFLICT_EXAMPLE},
    ),
)
async def trigger_assessment_formula_extraction(
    scheme_id: Annotated[UUID, Path(description="考核方案编号")],
    version_id: Annotated[UUID, Path(description="公式版本编号")],
    payload: TriggerFormulaExtractionRequest,
    ctx: TenantContextDep,
    tenant_session: TenantWriteSession,
    platform_session: PlatformSessionDep,
    settings: SettingsDep,
    clock: ClockDep,
) -> TriggerFormulaExtractionResponse:
    return await service.trigger_formula_extraction(
        ctx,
        tenant_session,
        platform_session,
        scheme_id=scheme_id,
        version_id=version_id,
        payload=payload,
        storage_root=settings.file_storage_root,
        clock=clock,
    )


@router.get(
    "/schemes/{scheme_id}/versions/{version_id}/diff",
    operation_id="diffAssessmentFormulaVersion",
    summary="将考核公式版本与上月（或指定基线）已发布版本自动对比差异",
    openapi_extra=route_policy(RouteCategory.TENANT, ASSESSMENT_SCHEME_READ),
    responses=contract_examples(_DIFF_EXAMPLE, errors={404: _NOT_FOUND_EXAMPLE, 409: _STATE_CONFLICT_EXAMPLE}),
)
async def diff_assessment_formula_version(
    scheme_id: Annotated[UUID, Path(description="考核方案编号")],
    version_id: Annotated[UUID, Path(description="公式版本编号")],
    ctx: TenantContextDep,
    tenant_session: TenantReadSession,
    baseline_version_id: Annotated[UUID | None, Query(description="可选指定对比基线公式版本编号")] = None,
) -> FormulaDiffResponse:
    return await service.get_formula_diff(
        ctx,
        tenant_session,
        scheme_id=scheme_id,
        version_id=version_id,
        baseline_version_id=baseline_version_id,
    )


@router.patch(
    "/schemes/{scheme_id}/versions/{version_id}",
    operation_id="updateAssessmentFormulaDraft",
    summary="编辑未发布考核公式草稿（修改指标自动失效对应确认并重置试算）",
    openapi_extra=route_policy(RouteCategory.TENANT, ASSESSMENT_FORMULA_EDIT),
    responses=contract_examples(
        _SAMPLE_VERSION,
        errors={403: _FORBIDDEN_EXAMPLE, 404: _NOT_FOUND_EXAMPLE, 409: _STATE_CONFLICT_EXAMPLE},
    ),
)
async def update_assessment_formula_draft(
    scheme_id: Annotated[UUID, Path(description="考核方案编号")],
    version_id: Annotated[UUID, Path(description="公式版本编号")],
    payload: UpdateFormulaDraftRequest,
    ctx: TenantContextDep,
    tenant_session: TenantWriteSession,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
) -> AssessmentFormulaVersionItem:
    return await service.update_formula_draft(
        ctx,
        tenant_session,
        platform_session,
        scheme_id=scheme_id,
        version_id=version_id,
        payload=payload,
        clock=clock,
    )


@router.post(
    "/schemes/{scheme_id}/versions/{version_id}/confirm-metrics",
    operation_id="confirmAssessmentFormulaMetrics",
    summary="逐条人工确认考核公式指标",
    openapi_extra=route_policy(RouteCategory.TENANT, ASSESSMENT_FORMULA_EDIT),
    responses=contract_examples(
        _SAMPLE_VERSION,
        errors={403: _FORBIDDEN_EXAMPLE, 404: _NOT_FOUND_EXAMPLE, 409: _STATE_CONFLICT_EXAMPLE},
    ),
)
async def confirm_assessment_formula_metrics(
    scheme_id: Annotated[UUID, Path(description="考核方案编号")],
    version_id: Annotated[UUID, Path(description="公式版本编号")],
    payload: ConfirmFormulaMetricsRequest,
    ctx: TenantContextDep,
    tenant_session: TenantWriteSession,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
) -> AssessmentFormulaVersionItem:
    return await service.confirm_formula_metrics(
        ctx,
        tenant_session,
        platform_session,
        scheme_id=scheme_id,
        version_id=version_id,
        payload=payload,
        clock=clock,
    )


@router.post(
    "/schemes/{scheme_id}/versions/{version_id}/trial-run",
    operation_id="trialRunAssessmentFormula",
    summary="使用标准答案样本数据试算考核公式（全指标确认且全断言通过后解锁发布申请）",
    openapi_extra=route_policy(RouteCategory.TENANT, ASSESSMENT_FORMULA_EDIT),
    responses=contract_examples(
        _TRIAL_EXAMPLE,
        errors={403: _FORBIDDEN_EXAMPLE, 404: _NOT_FOUND_EXAMPLE, 409: _STATE_CONFLICT_EXAMPLE},
    ),
)
async def trial_run_assessment_formula(
    scheme_id: Annotated[UUID, Path(description="考核方案编号")],
    version_id: Annotated[UUID, Path(description="公式版本编号")],
    payload: TrialRunFormulaRequest,
    ctx: TenantContextDep,
    tenant_session: TenantWriteSession,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
) -> TrialRunFormulaResponse:
    return await service.trial_run_formula(
        ctx,
        tenant_session,
        platform_session,
        scheme_id=scheme_id,
        version_id=version_id,
        payload=payload,
        clock=clock,
    )


@router.post(
    "/schemes/{scheme_id}/versions/{version_id}/request-publish",
    operation_id="requestAssessmentFormulaPublish",
    summary="发起考核公式发布双人高危审批申请（锁定 definition_hash）",
    status_code=status.HTTP_201_CREATED,
    openapi_extra=route_policy(RouteCategory.TENANT, ASSESSMENT_FORMULA_PUBLISH_REQUEST),
    responses=contract_examples(
        _APPROVAL_EXAMPLE,
        status_code=status.HTTP_201_CREATED,
        errors={403: _FORBIDDEN_EXAMPLE, 404: _NOT_FOUND_EXAMPLE, 409: _STATE_CONFLICT_EXAMPLE},
    ),
)
async def request_assessment_formula_publish(
    scheme_id: Annotated[UUID, Path(description="考核方案编号")],
    version_id: Annotated[UUID, Path(description="公式版本编号")],
    payload: RequestFormulaPublishRequest,
    ctx: TenantContextDep,
    tenant_session: TenantWriteSession,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
) -> ApprovalDetail:
    return await service.request_formula_publish(
        ctx,
        tenant_session,
        platform_session,
        scheme_id=scheme_id,
        version_id=version_id,
        payload=payload,
        clock=clock,
    )


@router.post(
    "/schemes/{scheme_id}/versions/{version_id}/revisions",
    operation_id="createAssessmentFormulaRevision",
    summary="基于已发布或已被替代公式克隆新建修订版本（version_no + 1）",
    status_code=status.HTTP_201_CREATED,
    openapi_extra=route_policy(RouteCategory.TENANT, ASSESSMENT_FORMULA_EDIT),
    responses=contract_examples(
        _SAMPLE_VERSION,
        status_code=status.HTTP_201_CREATED,
        errors={403: _FORBIDDEN_EXAMPLE, 404: _NOT_FOUND_EXAMPLE, 409: _STATE_CONFLICT_EXAMPLE},
    ),
)
async def create_assessment_formula_revision(
    scheme_id: Annotated[UUID, Path(description="考核方案编号")],
    version_id: Annotated[UUID, Path(description="源已发布公式版本编号")],
    payload: CreateFormulaRevisionRequest,
    ctx: TenantContextDep,
    tenant_session: TenantWriteSession,
    platform_session: PlatformSessionDep,
    settings: SettingsDep,
    clock: ClockDep,
) -> AssessmentFormulaVersionItem:
    return await service.create_formula_revision(
        ctx,
        tenant_session,
        platform_session,
        scheme_id=scheme_id,
        version_id=version_id,
        payload=payload,
        storage_root=settings.file_storage_root,
        clock=clock,
    )


@router.get(
    "/runs/scheme-options",
    operation_id="listAssessmentRunSchemeOptions",
    summary="查询可用于发起计算与筛选的考核方案选项清单",
    openapi_extra=route_policy(RouteCategory.TENANT, ASSESSMENT_RUN_EXECUTE),
    responses=contract_examples(_RUN_SCHEME_OPTIONS_EXAMPLE, errors={403: _FORBIDDEN_EXAMPLE}),
)
async def list_assessment_run_scheme_options(
    ctx: TenantContextDep,
    tenant_session: TenantReadSession,
) -> AssessmentRunSchemeOptionsResponse:
    return await service.list_assessment_run_scheme_options(ctx, tenant_session)


@router.get(
    "/runs",
    operation_id="listAssessmentRuns",
    summary="分页查询月度考核计算批次列表（含实时阶段进度与问题计数）",
    openapi_extra=route_policy(RouteCategory.TENANT, ASSESSMENT_RUN_EXECUTE),
    responses=contract_examples(_RUN_LIST_EXAMPLE, errors={403: _FORBIDDEN_EXAMPLE}),
)
async def list_assessment_runs(
    ctx: TenantContextDep,
    tenant_session: TenantReadSession,
    scheme_id: Annotated[UUID | None, Query(description="按考核方案编号筛选")] = None,
    assessment_month: Annotated[
        str | None,
        Query(pattern=r"^\d{4}-(0[1-9]|1[0-2])$", description="按考核月份 YYYY-MM 筛选"),
    ] = None,
    status_filter: Annotated[
        AssessmentRunBatchStatus | None,
        Query(alias="status", description="按计算状态筛选"),
    ] = None,
    page: int = Query(default=1, ge=1, description="页码"),
    page_size: int = Query(default=20, ge=1, le=200, description="每页条数"),
) -> AssessmentRunBatchListResponse:
    return await service.list_assessment_runs(
        ctx,
        tenant_session,
        ListAssessmentRunsQuery(
            scheme_id=scheme_id,
            assessment_month=assessment_month,
            status=status_filter,
            page=page,
            page_size=page_size,
        ),
    )


@router.post(
    "/runs",
    operation_id="launchAssessmentRun",
    summary="发起月度考核正式计算（经租户发件箱投递异步取数、快照与校验任务）",
    status_code=status.HTTP_202_ACCEPTED,
    openapi_extra=route_policy(RouteCategory.TENANT, ASSESSMENT_RUN_EXECUTE),
    responses=contract_examples(
        _SAMPLE_RUN_BATCH_DETAIL,
        status_code=status.HTTP_202_ACCEPTED,
        errors={403: _FORBIDDEN_EXAMPLE, 404: _NOT_FOUND_EXAMPLE, 409: _RUN_CONFLICT_EXAMPLE},
    ),
)
async def launch_assessment_run(
    payload: LaunchAssessmentRunRequest,
    ctx: TenantContextDep,
    tenant_session: TenantWriteSession,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
) -> AssessmentRunBatchDetail:
    return await service.launch_assessment_run(
        ctx,
        tenant_session,
        platform_session,
        payload=payload,
        clock=clock,
    )


@router.get(
    "/runs/{batch_id}",
    operation_id="getAssessmentRun",
    summary="查看单个计算批次详情、各阶段耗时、快照校验值与结构化问题清单",
    openapi_extra=route_policy(RouteCategory.TENANT, ASSESSMENT_RUN_EXECUTE),
    responses=contract_examples(
        _SAMPLE_RUN_BATCH_DETAIL,
        errors={403: _FORBIDDEN_EXAMPLE, 404: _NOT_FOUND_EXAMPLE},
    ),
)
async def get_assessment_run(
    batch_id: Annotated[UUID, Path(description="计算批次编号")],
    ctx: TenantContextDep,
    tenant_session: TenantReadSession,
) -> AssessmentRunBatchDetail:
    return await service.get_assessment_run(
        ctx,
        tenant_session,
        batch_id=batch_id,
    )


@router.get(
    "/results/options",
    operation_id="listAssessmentResultOptions",
    summary="查询考核结果页筛选联动选项（数据范围内可见方案、月份、成功批次与固化部门）",
    openapi_extra=route_policy(RouteCategory.TENANT, ASSESSMENT_RESULT_READ),
    responses=contract_examples(_RESULT_OPTIONS_EXAMPLE, errors={403: _FORBIDDEN_EXAMPLE}),
)
async def list_assessment_result_options(
    ctx: TenantContextDep,
    tenant_session: TenantReadSession,
    platform_session: PlatformSessionDep,
    scheme_id: Annotated[UUID | None, Query(description="按考核方案编号联动筛选")] = None,
    assessment_month: Annotated[
        str | None,
        Query(pattern=r"^\d{4}-(0[1-9]|1[0-2])$", description="按考核月份 YYYY-MM 联动筛选"),
    ] = None,
) -> AssessmentResultOptionsResponse:
    return await service.list_assessment_result_options(
        ctx,
        tenant_session,
        platform_session,
        scheme_id=scheme_id,
        assessment_month=assessment_month,
    )


@router.get(
    "/results",
    operation_id="listAssessmentResults",
    summary="服务端分页查询月度考核结果（默认当前生效批次，可切换历史批次，经固化部门数据范围与字段策略过滤）",
    openapi_extra=route_policy(RouteCategory.TENANT, ASSESSMENT_RESULT_READ),
    responses=contract_examples(
        _RESULT_LIST_EXAMPLE,
        errors={403: _FORBIDDEN_EXAMPLE, 422: _RESULT_RANGE_ERROR_EXAMPLE},
    ),
)
async def list_assessment_results(
    ctx: TenantContextDep,
    tenant_session: TenantReadSession,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
    scheme_id: Annotated[UUID | None, Query(description="按考核方案编号筛选")] = None,
    assessment_month: Annotated[
        str | None,
        Query(pattern=r"^\d{4}-(0[1-9]|1[0-2])$", description="按考核月份 YYYY-MM 筛选"),
    ] = None,
    batch_id: Annotated[UUID | None, Query(description="可选指定历史成功批次编号（不传则查当前生效批次）")] = None,
    department_id: Annotated[UUID | None, Query(description="按计算时固化的部门编号筛选")] = None,
    keyword: Annotated[str | None, Query(max_length=64, description="按固化员工姓名或工号关键字筛选")] = None,
    min_score: Annotated[float | None, Query(description="综合总分下限（含）")] = None,
    max_score: Annotated[float | None, Query(description="综合总分上限（含）")] = None,
    sort_by: Annotated[
        AssessmentResultSortBy,
        Query(description="排序字段：rank / total_score / employee_no / employee_name"),
    ] = "rank",
    sort_order: Annotated[AssessmentResultSortOrder, Query(description="排序方向：asc / desc")] = "asc",
    page: int = Query(default=1, ge=1, description="页码"),
    page_size: int = Query(default=20, ge=1, le=200, description="每页条数"),
) -> AssessmentResultListResponse:
    return await service.list_assessment_results(
        ctx,
        tenant_session,
        platform_session,
        ListAssessmentResultsQuery(
            scheme_id=scheme_id,
            assessment_month=assessment_month,
            batch_id=batch_id,
            department_id=department_id,
            keyword=keyword,
            min_score=min_score,
            max_score=max_score,
            sort_by=sort_by,
            sort_order=sort_order,
            page=page,
            page_size=page_size,
        ),
        clock=clock,
    )


_SAMPLE_RESULT_EXPORT_ID = UUID("00000000-0000-4000-8000-000000000975")
_SAMPLE_RESULT_EXPORT_FINISHED_AT = datetime(2026, 12, 11, 10, 0, 5, tzinfo=UTC)
_SAMPLE_RESULT_EXPORT_EXPIRES_AT = datetime(2026, 12, 18, 10, 0, 5, tzinfo=UTC)
_SAMPLE_RESULT_XLSX_BASE64 = "UEsDBBQAAAAIAAAAIQAAAAAAAAAAAAAAAAAJAAAAdGVzdC54bHN4UEsFBgAAAAABAAEAOwAAADcAAAAAAA=="

_RESULT_EXPORT_READY_EXAMPLE = ExportJobResponse(
    export_id=_SAMPLE_RESULT_EXPORT_ID,
    scope=ExportScope.ALL_FILTERED,
    status=ExportJobStatus.READY,
    row_count=2,
    file_name="考核结果_20261211_180005.xlsx",
    created_at=_SAMPLE_TS,
    finished_at=_SAMPLE_RESULT_EXPORT_FINISHED_AT,
    expires_at=_SAMPLE_RESULT_EXPORT_EXPIRES_AT,
    error_message=None,
)
_RESULT_EXPORT_QUEUED_EXAMPLE = ExportJobResponse(
    export_id=_SAMPLE_RESULT_EXPORT_ID,
    scope=ExportScope.ALL_FILTERED,
    status=ExportJobStatus.QUEUED,
    row_count=2500,
    file_name=None,
    created_at=_SAMPLE_TS,
    finished_at=None,
    expires_at=None,
    error_message=None,
)
_RESULT_EXPORT_NOT_FOUND_EXAMPLE = ErrorResponse(
    code=ErrorCode.NOT_FOUND,
    message="导出任务不存在",
    detail=None,
)
_RESULT_EXPORT_ROW_LIMIT_EXAMPLE = ErrorResponse(
    code=ErrorCode.EXPORT_ROW_LIMIT_EXCEEDED,
    message="符合条件的记录共 120000 行，超过单次导出上限 100000 行，请缩小筛选条件后重试",
    detail={"row_count": 120000, "limit": 100000},
)
_RESULT_EXPORT_STALE_EXAMPLE = ErrorResponse(
    code=ErrorCode.EXPORT_STALE,
    message="您的访问或导出权限已变化，旧导出文件不可下载，请按当前权限重新生成",
    detail={"reason": "authorization_changed"},
)
_RESULT_EXPORT_NOT_RETRYABLE_EXAMPLE = ErrorResponse(
    code=ErrorCode.TASK_NOT_RETRYABLE,
    message="该任务失败原因不可手动重试，请修正前置条件后重新发起",
    detail={"status": "failed", "reason": "non_retryable"},
)


@router.post(
    "/results/exports",
    operation_id="createAssessmentResultExport",
    summary="发起月度考核结果正式导出（同步返回 201，异步发件箱排队返回 202）",
    status_code=status.HTTP_201_CREATED,
    response_model=ExportJobResponse,
    openapi_extra=route_policy(RouteCategory.TENANT, ASSESSMENT_RESULT_EXPORT),
    responses={
        **contract_examples(
            _RESULT_EXPORT_READY_EXAMPLE,
            status_code=status.HTTP_201_CREATED,
            errors={
                403: _FORBIDDEN_EXAMPLE,
                422: _RESULT_EXPORT_ROW_LIMIT_EXAMPLE,
            },
        ),
        202: {
            "model": ExportJobResponse,
            "description": "异步导出任务已入队（超过同步阈值但未超异步硬上限）",
            "content": {"application/json": {"example": _RESULT_EXPORT_QUEUED_EXAMPLE.model_dump(mode="json")}},
        },
    },
)
async def create_assessment_result_export(
    payload: CreateAssessmentResultExportRequest,
    ctx: TenantContextDep,
    platform_session: PlatformSessionDep,
    tenant_session: TenantWriteSession,
    settings: SettingsDep,
    clock: ClockDep,
) -> Response:
    status_code, job = await service.create_assessment_result_export(
        ctx,
        tenant_session,
        platform_session,
        payload=payload,
        storage_root=settings.file_storage_root,
        clock=clock,
    )
    return JSONResponse(status_code=status_code, content=job.model_dump(mode="json"))


@router.get(
    "/results/exports/{export_id}",
    operation_id="getAssessmentResultExport",
    summary="查询本人发起的考核结果导出任务状态",
    openapi_extra=route_policy(RouteCategory.TENANT, ASSESSMENT_RESULT_EXPORT),
    responses=contract_examples(
        _RESULT_EXPORT_READY_EXAMPLE,
        errors={
            403: _FORBIDDEN_EXAMPLE,
            404: _RESULT_EXPORT_NOT_FOUND_EXAMPLE,
        },
    ),
)
async def get_assessment_result_export(
    export_id: Annotated[UUID, Path(description="导出任务编号")],
    ctx: TenantContextDep,
    tenant_session: TenantReadSession,
) -> ExportJobResponse:
    return await service.get_assessment_result_export(
        ctx,
        tenant_session,
        export_id=export_id,
    )


@router.post(
    "/results/exports/{export_id}/retry",
    operation_id="retryAssessmentResultExport",
    summary="手动重试失败且可重试的考核结果异步导出任务",
    status_code=status.HTTP_202_ACCEPTED,
    openapi_extra=route_policy(RouteCategory.TENANT, ASSESSMENT_RESULT_EXPORT),
    responses=contract_examples(
        _RESULT_EXPORT_QUEUED_EXAMPLE,
        status_code=status.HTTP_202_ACCEPTED,
        errors={
            403: _FORBIDDEN_EXAMPLE,
            404: _RESULT_EXPORT_NOT_FOUND_EXAMPLE,
            409: _RESULT_EXPORT_NOT_RETRYABLE_EXAMPLE,
        },
    ),
)
async def retry_assessment_result_export(
    export_id: Annotated[UUID, Path(description="导出任务编号")],
    ctx: TenantContextDep,
    platform_session: PlatformSessionDep,
    tenant_session: TenantWriteSession,
    clock: ClockDep,
) -> ExportJobResponse:
    return await service.retry_assessment_result_export(
        ctx,
        tenant_session,
        platform_session,
        export_id=export_id,
        clock=clock,
    )


@router.get(
    "/results/exports/{export_id}/file",
    operation_id="downloadAssessmentResultExport",
    summary="逐行对称复核当前授权并下载考核结果导出 .xlsx 文件",
    response_class=Response,
    openapi_extra=route_policy(RouteCategory.TENANT, ASSESSMENT_RESULT_EXPORT),
    responses={
        200: {
            "description": "带水印的考核结果导出 .xlsx 二进制文件流",
            "headers": {
                "Content-Disposition": {
                    "description": "RFC 5987 中文附件下载头",
                    "schema": {"type": "string"},
                }
            },
            "content": {
                XLSX_MEDIA_TYPE: {
                    "schema": {"type": "string", "format": "binary"},
                    "example": _SAMPLE_RESULT_XLSX_BASE64,
                }
            },
        },
        403: {
            "model": ErrorResponse,
            "content": {"application/json": {"example": _FORBIDDEN_EXAMPLE.model_dump(mode="json")}},
        },
        404: {
            "model": ErrorResponse,
            "content": {"application/json": {"example": _RESULT_EXPORT_NOT_FOUND_EXAMPLE.model_dump(mode="json")}},
        },
        409: {
            "model": ErrorResponse,
            "content": {"application/json": {"example": _RESULT_EXPORT_STALE_EXAMPLE.model_dump(mode="json")}},
        },
    },
)
async def download_assessment_result_export(
    export_id: Annotated[UUID, Path(description="导出任务编号")],
    ctx: TenantContextDep,
    platform_session: PlatformSessionDep,
    tenant_session: TenantWriteSession,
    settings: SettingsDep,
    clock: ClockDep,
) -> Response:
    return await service.download_assessment_result_export(
        ctx,
        tenant_session,
        platform_session,
        export_id=export_id,
        storage_root=settings.file_storage_root,
        delivery_mode=settings.file_delivery_mode,
        clock=clock,
    )


@router.get(
    "/results/{result_id}",
    operation_id="getAssessmentResultDetail",
    summary="查看单条月度考核结果得分下钻明细（逐指标计算步骤、公式版本与输入快照，受数据范围与字段策略约束）",
    openapi_extra=route_policy(RouteCategory.TENANT, ASSESSMENT_RESULT_READ),
    responses=contract_examples(
        _RESULT_DETAIL_EXAMPLE,
        errors={403: _FORBIDDEN_EXAMPLE, 404: _RESULT_NOT_FOUND_EXAMPLE},
    ),
)
async def get_assessment_result_detail(
    result_id: Annotated[UUID, Path(description="考核结果记录编号")],
    ctx: TenantContextDep,
    tenant_session: TenantReadSession,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
) -> AssessmentResultDetail:
    return await service.get_assessment_result_detail(
        ctx,
        tenant_session,
        platform_session,
        result_id=result_id,
        clock=clock,
    )


@router.get(
    "/dashboard/options",
    operation_id="listAssessmentDashboardOptions",
    summary="查询考核看板可选方案与月份联动选项（受 assessment:dashboard:read 与数据范围过滤）",
    openapi_extra=route_policy(RouteCategory.TENANT, ASSESSMENT_DASHBOARD_READ),
    responses=contract_examples(_DASHBOARD_OPTIONS_EXAMPLE, errors={403: _FORBIDDEN_EXAMPLE}),
)
async def list_assessment_dashboard_options(
    ctx: TenantContextDep,
    tenant_session: TenantReadSession,
    platform_session: PlatformSessionDep,
    scheme_id: Annotated[UUID | None, Query(description="按考核方案编号联动筛选可选月份")] = None,
) -> AssessmentDashboardOptionsResponse:
    return await service.list_assessment_dashboard_options(
        ctx,
        tenant_session,
        platform_session,
        scheme_id=scheme_id,
    )


@router.get(
    "/dashboard",
    operation_id="getAssessmentDashboard",
    summary="聚合查询考核看板 KPI 汇总、环比增量、得分分布、固化部门平均分对比与近 12 个月趋势",
    openapi_extra=route_policy(RouteCategory.TENANT, ASSESSMENT_DASHBOARD_READ),
    responses=contract_examples(_DASHBOARD_EXAMPLE, errors={403: _FORBIDDEN_EXAMPLE}),
)
async def get_assessment_dashboard(
    ctx: TenantContextDep,
    tenant_session: TenantReadSession,
    platform_session: PlatformSessionDep,
    scheme_id: Annotated[
        UUID | None,
        Query(description="考核方案编号（省略时自动选取数据范围内最新有数据的方案）"),
    ] = None,
    assessment_month: Annotated[
        str | None,
        Query(
            pattern=r"^\d{4}-(0[1-9]|1[0-2])$",
            description="考核月份 YYYY-MM（省略时自动选取该方案最新有当前生效数据的月份）",
        ),
    ] = None,
) -> AssessmentDashboardResponse:
    return await service.get_assessment_dashboard(
        ctx,
        tenant_session,
        platform_session,
        scheme_id=scheme_id,
        assessment_month=assessment_month,
    )
