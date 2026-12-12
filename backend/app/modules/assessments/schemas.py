"""租户考核方案、公式版本、对比差异、试算与发布审批接口契约模型（v2 Pack 5）。"""

from __future__ import annotations

from datetime import datetime
from typing import Final, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

from app.auth.field_policy import FieldPolicyLevel
from app.db.tenant.assessments import (
    AssessmentFormulaVersionStatus,
    AssessmentRunBatchStatus,
    AssessmentSchemeStatus,
)
from app.db.tenant.object_grants import ObjectGrantAccessLevel, ObjectGrantGranteeType
from app.engine.formulas.models import EFFECTIVE_MONTH_PATTERN, METRIC_CODE_PATTERN, FormulaDefinition
from app.engine.runner import AssessmentRunResult
from app.engine.sources import (
    FETCH_MONTH_PLACEHOLDER,
    MAX_FETCH_PREVIEW_LIMIT,
    MAX_FETCH_SQL_LENGTH,
    FetchPreviewColumn,
    InputValidationIssue,
)
from app.modules.approvals.schemas import ApprovalDetail
from app.modules.exports.schemas import (
    XLSX_MEDIA_TYPE,
    ExportJobResponse,
    ExportJobStatus,
    ExportScope,
)
from app.tasks.dispatch import TenantTaskPayload

SCHEME_CODE_PATTERN: Final[str] = r"^[a-z][a-z0-9_-]{1,31}$"
ASSESSMENT_EXTRACT_FORMULA_TASK_NAME: Final[str] = "assessments.extract_formula"
ASSESSMENT_RUN_EXECUTE_TASK_NAME: Final[str] = "assessments.run_monthly_calculation"


class AssessmentExtractFormulaPayload(TenantTaskPayload):
    """考核方案 AI 结构化公式提取异步任务参数（v1）。"""

    formula_version_id: UUID = Field(description="目标考核公式版本编号")
    scheme_id: UUID = Field(description="所属考核方案编号")
    initiator_account_id: UUID = Field(description="发起人平台账号编号")
    initiator_employee_id: UUID = Field(description="发起人租户员工编号")


class AssessmentRunExecutePayload(TenantTaskPayload):
    """月度考核正式计算异步任务参数（v1）。"""

    batch_id: UUID = Field(description="目标计算批次编号")
    scheme_id: UUID = Field(description="所属考核方案编号")
    assessment_month: str = Field(pattern=EFFECTIVE_MONTH_PATTERN, description="计算考核月份（YYYY-MM）")
    initiator_account_id: UUID = Field(description="发起人平台账号编号")
    initiator_employee_id: UUID = Field(description="发起人租户员工编号")


class AssessmentCollaboratorInput(BaseModel):
    """考核方案对象级协作者授权入参条目。"""

    model_config = ConfigDict(extra="forbid")

    grantee_type: ObjectGrantGranteeType = Field(description="被授权主体类型：employee / department")
    grantee_id: UUID = Field(description="被授权员工或部门编号")
    include_descendants: bool = Field(default=False, description="部门授权时是否包含下级部门")
    access_level: ObjectGrantAccessLevel = Field(description="对象级访问级别：read / edit")


class AssessmentCollaboratorItem(BaseModel):
    """考核方案对象级协作者授权展示条目。"""

    model_config = ConfigDict(extra="forbid")

    id: UUID
    grantee_type: ObjectGrantGranteeType
    grantee_id: UUID
    grantee_name: str
    include_descendants: bool
    access_level: ObjectGrantAccessLevel
    granted_by_employee_id: UUID
    granted_at: datetime


class UpdateAssessmentCollaboratorsRequest(BaseModel):
    """整体更新考核方案对象级协作者请求体。"""

    model_config = ConfigDict(extra="forbid")

    expected_collaborators_version: int = Field(ge=1, description="客户端当前持有的协作者清单乐观锁版本号")
    grants: list[AssessmentCollaboratorInput] = Field(
        default_factory=list,
        max_length=200,
        description="协作者授权清单（整表替换）",
    )


class AssessmentCollaboratorsResponse(BaseModel):
    """考核方案对象级协作者清单响应。"""

    model_config = ConfigDict(extra="forbid")

    scheme_id: UUID
    collaborators_version: int = Field(description="协作者清单乐观锁版本号（整表替换成功后加 1）")
    grants: list[AssessmentCollaboratorItem]


class CreateAssessmentSchemeRequest(BaseModel):
    """新建租户考核方案请求体。"""

    model_config = ConfigDict(extra="forbid")

    code: str = Field(pattern=SCHEME_CODE_PATTERN, description="考核方案唯一编码（2–32 位小写字母、数字、_ 或 -）")
    name: str = Field(min_length=1, max_length=120, description="考核方案中文名称")
    description: str | None = Field(default=None, max_length=500, description="考核方案说明（选填）")
    department_id: UUID = Field(description="归属部门域编号")
    default_data_source_id: UUID | None = Field(default=None, description="默认关联只读业务数据源编号（选填）")


class UpdateAssessmentSchemeRequest(BaseModel):
    """编辑考核方案基本信息请求体（乐观锁）。"""

    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=1, description="乐观锁版本号")
    name: str | None = Field(default=None, min_length=1, max_length=120, description="考核方案中文名称")
    description: str | None = Field(default=None, max_length=500, description="考核方案说明（传空字符串可清空）")
    department_id: UUID | None = Field(default=None, description="归属部门域编号")
    default_data_source_id: UUID | None = Field(default=None, description="默认关联只读业务数据源编号")
    clear_default_data_source: bool = Field(default=False, description="是否清空默认数据源")
    status: AssessmentSchemeStatus | None = Field(default=None, description="方案状态：active / archived")


class ListAssessmentSchemesQuery(BaseModel):
    """分页查询考核方案列表入参。"""

    model_config = ConfigDict(extra="forbid")

    keyword: str | None = Field(default=None, max_length=64)
    status: AssessmentSchemeStatus | None = None
    department_id: UUID | None = None
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=20, ge=1, le=200)


class AssessmentSchemeItem(BaseModel):
    """单个考核方案详情与摘要视图。"""

    model_config = ConfigDict(extra="forbid")

    id: UUID
    code: str
    name: str
    description: str | None = None
    department_id: UUID
    owner_employee_id: UUID
    default_data_source_id: UUID | None = None
    status: AssessmentSchemeStatus
    version: int
    can_edit: bool
    created_at: datetime
    updated_at: datetime


class AssessmentSchemeListResponse(BaseModel):
    """考核方案分页列表响应。"""

    model_config = ConfigDict(extra="forbid")

    items: list[AssessmentSchemeItem]
    total: int = Field(ge=0)
    page: int = Field(ge=1)
    page_size: int = Field(ge=1)


class AssessmentFetchRequiredColumn(BaseModel):
    """方案取数结果必须包含的列元数据提示。"""

    model_config = ConfigDict(extra="forbid")

    column_name: str = Field(description="要求返回的列名")
    label: str = Field(description="字段中文名称")
    data_type: str = Field(description="期望逻辑类型")
    is_key_column: bool = Field(default=False, description="是否为公式校验规则中的员工工号主键列")


class AssessmentSchemeFetchConfigResponse(BaseModel):
    """考核方案级取数配置视图（包含月份参数约定与最新已发布公式必填列提示）。"""

    model_config = ConfigDict(extra="forbid")

    scheme_id: UUID = Field(description="考核方案编号")
    configured: bool = Field(description="是否已保存取数配置")
    data_source_id: UUID | None = Field(default=None, description="已保存的取数业务数据源编号")
    effective_data_source_id: UUID | None = Field(
        default=None,
        description="默认建议使用的业务数据源编号（已保存数据源优先，否则回退方案默认数据源）",
    )
    data_source_code: str | None = Field(default=None, description="当前取数数据源编码")
    data_source_name: str | None = Field(default=None, description="当前取数数据源名称")
    fetch_sql: str | None = Field(default=None, description="已保存的只读取数 SQL")
    month_parameter_name: str = Field(
        default=FETCH_MONTH_PLACEHOLDER,
        description="取数 SQL 约定的考核月份命名参数占位符（固定为 $effective_month，格式 YYYY-MM）",
    )
    scheme_version: int = Field(ge=1, description="考核方案当前乐观锁版本号")
    can_edit: bool = Field(description="当前账号是否可修改该方案的取数配置")
    updated_at: datetime | None = Field(default=None, description="取数配置最近更新时间")
    updated_by_employee_id: UUID | None = Field(default=None, description="取数配置最近修改人员工编号")
    latest_published_formula_version_id: UUID | None = Field(
        default=None,
        description="当前方案最新已发布公式版本编号（供核对必填输入列）",
    )
    latest_published_effective_month: str | None = Field(
        default=None,
        description="最新已发布公式版本的生效月份（YYYY-MM）",
    )
    latest_published_version_no: int | None = Field(default=None, description="最新已发布公式版本号")
    key_column: str = Field(default="employee_no", description="校验规则要求的员工工号列名")
    required_columns: list[AssessmentFetchRequiredColumn] = Field(
        default_factory=list,
        description="取数 SQL 必须返回的工号列与已发布公式必填输入列清单",
    )


class UpdateAssessmentSchemeFetchConfigRequest(BaseModel):
    """保存或更新考核方案级取数配置请求体（乐观锁 + 只读 SQL 校验）。"""

    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=1, description="考核方案乐观锁版本号")
    data_source_id: UUID = Field(description="取数使用的只读业务数据源编号")
    fetch_sql: str = Field(
        min_length=1,
        max_length=MAX_FETCH_SQL_LENGTH,
        description="只读取数 SQL（仅允许单条 SELECT/WITH，月份参数为 $effective_month，格式 YYYY-MM）",
    )


class PreviewAssessmentFetchRequest(BaseModel):
    """按月份执行考核方案取数预览请求体（支持限行与超时；临时覆盖数据源/SQL 仅限具编辑权成员）。"""

    model_config = ConfigDict(extra="forbid")

    effective_month: str = Field(pattern=EFFECTIVE_MONTH_PATTERN, description="预览考核月份（YYYY-MM）")
    data_source_id: UUID | None = Field(
        default=None,
        description="可选临时覆盖业务数据源编号（用于保存前试跑，仅具编辑权成员可用）",
    )
    fetch_sql: str | None = Field(
        default=None,
        max_length=MAX_FETCH_SQL_LENGTH,
        description="可选临时覆盖只读取数 SQL（用于保存前试跑，仅具编辑权成员可用）",
    )
    limit: int = Field(
        default=50,
        ge=1,
        le=MAX_FETCH_PREVIEW_LIMIT,
        description="最多返回预览行数（默认 50，上限 200）",
    )
    timeout_seconds: int = Field(
        default=10,
        ge=1,
        le=30,
        description="取数查询超时上限（秒，默认 10，上限 30）",
    )


class PreviewAssessmentFetchResponse(BaseModel):
    """按月份执行考核方案取数预览响应（列清单、样例行与公式必填列核验结果）。"""

    model_config = ConfigDict(extra="forbid")

    scheme_id: UUID = Field(description="考核方案编号")
    data_source_id: UUID = Field(description="本次预览使用的业务数据源编号")
    effective_month: str = Field(description="本次预览的考核月份（YYYY-MM）")
    columns: list[FetchPreviewColumn] = Field(description="SQL 返回的列清单（含列名与数据类型）")
    rows: list[dict[str, JsonValue]] = Field(description="前若干行预览数据记录")
    returned_row_count: int = Field(ge=0, description="本次返回的行数")
    limit: int = Field(ge=1, description="本次生效的行数上限")
    truncated: bool = Field(description="源结果集是否超过行数上限而被截断")
    elapsed_ms: int = Field(ge=0, description="本次预览查询耗时（毫秒）")
    key_column: str = Field(description="本次核验的员工工号主键列名")
    checked_formula_version_id: UUID | None = Field(
        default=None,
        description="本次核验所依据的已发布公式版本编号（生效月份不晚于预览月份的最新已发布版本）",
    )
    checked_formula_effective_month: str | None = Field(default=None, description="所依据已发布公式的生效月份")
    checked_formula_version_no: int | None = Field(default=None, description="所依据已发布公式的版本号")
    required_columns: list[str] = Field(default_factory=list, description="本次已核验通过的必填列名清单")


class CreateFormulaVersionRequest(BaseModel):
    """在指定考核方案下新建月度公式版本请求体。"""

    model_config = ConfigDict(extra="forbid")

    effective_month: str = Field(pattern=EFFECTIVE_MONTH_PATTERN, description="生效月份（YYYY-MM）")
    source_file_id: UUID | None = Field(default=None, description="已暂存上传的考核方案文档文件编号（选填）")
    data_source_id: UUID | None = Field(default=None, description="关联只读业务数据源编号（默认继承方案配置）")
    formula_definition: FormulaDefinition | None = Field(default=None, description="可选初始结构化公式定义")


class TriggerFormulaExtractionRequest(BaseModel):
    """触发考核方案 AI 结构化公式提取请求体。"""

    model_config = ConfigDict(extra="forbid")

    expected_row_version: int = Field(ge=1, description="公式版本乐观锁版本号")
    source_file_id: UUID | None = Field(default=None, description="新绑定的暂存方案文档编号（若未绑定则必填）")
    data_source_id: UUID | None = Field(default=None, description="可选覆盖数据源编号（用于注入白名单表列元数据）")


class TriggerFormulaExtractionResponse(BaseModel):
    """触发考核方案 AI 提取任务响应。"""

    model_config = ConfigDict(extra="forbid")

    formula_version_id: UUID
    status: AssessmentFormulaVersionStatus
    task_business_op_id: UUID
    row_version: int


class UpdateFormulaDraftRequest(BaseModel):
    """编辑未发布公式版本草稿请求体（任何指标变更自动使对应确认与试算结果失效）。"""

    model_config = ConfigDict(extra="forbid")

    expected_row_version: int = Field(ge=1, description="公式版本乐观锁版本号")
    formula_definition: FormulaDefinition = Field(description="更新后的完整结构化公式定义")
    data_source_id: UUID | None = Field(default=None, description="可选更新关联业务数据源编号")


class ConfirmFormulaMetricsRequest(BaseModel):
    """逐条人工确认考核指标请求体。"""

    model_config = ConfigDict(extra="forbid")

    expected_row_version: int = Field(ge=1, description="公式版本乐观锁版本号")
    metric_codes: list[str] = Field(min_length=1, max_length=200, description="本次确认通过的指标编码清单")


class MetricConfirmationItem(BaseModel):
    """单个考核指标的人工确认记录视图。"""

    model_config = ConfigDict(extra="forbid")

    metric_code: str = Field(pattern=METRIC_CODE_PATTERN)
    metric_hash: str
    confirmed_by_employee_id: UUID
    confirmed_at: datetime
    is_valid: bool


class TrialRunExpectedMetricScore(BaseModel):
    """单条样本员工单个指标的标准答案断言。"""

    model_config = ConfigDict(extra="forbid")

    metric_code: str = Field(pattern=METRIC_CODE_PATTERN, description="指标编码")
    expected_final_score: float = Field(description="期望最终分项得分")


class TrialRunExpectation(BaseModel):
    """单条样本员工的标准答案预期结果。"""

    model_config = ConfigDict(extra="forbid")

    employee_no: str = Field(min_length=1, max_length=64, description="样本员工工号（与 sample_rows 主键列对应）")
    expected_total_score: float | None = Field(default=None, description="期望综合总分")
    expected_metrics: list[TrialRunExpectedMetricScore] = Field(
        default_factory=list,
        description="期望逐指标最终得分清单（选填）",
    )

    @model_validator(mode="after")
    def _ensure_at_least_one_assertion(self) -> TrialRunExpectation:
        if self.expected_total_score is None and not self.expected_metrics:
            raise ValueError(f"样本员工 {self.employee_no} 至少需要提供期望总分或一项指标预期得分")
        return self


class TrialRunFormulaRequest(BaseModel):
    """标准答案样本试算请求体（调用纯 Polars 引擎验证预期得分后解锁发布审批）。"""

    model_config = ConfigDict(extra="forbid")

    expected_row_version: int = Field(ge=1, description="公式版本乐观锁版本号")
    sample_rows: list[dict[str, float | int | str | None]] = Field(
        min_length=1,
        max_length=200,
        description="样本输入宽表记录（字段须匹配公式 inputs 声明）",
    )
    expectations: list[TrialRunExpectation] = Field(
        min_length=1,
        max_length=200,
        description="标准答案预期得分断言清单",
    )


class TrialRunMetricComparison(BaseModel):
    """单个指标试算对比明细。"""

    model_config = ConfigDict(extra="forbid")

    metric_code: str
    metric_name: str
    expected_final_score: float | None = None
    actual_final_score: float
    passed: bool
    delta: float | None = None


class TrialRunEmployeeComparison(BaseModel):
    """单个样本员工试算对比明细。"""

    model_config = ConfigDict(extra="forbid")

    employee_no: str
    department_code: str
    expected_total_score: float | None = None
    actual_total_score: float
    total_passed: bool
    total_delta: float | None = None
    metrics: list[TrialRunMetricComparison]
    passed: bool


class TrialRunFormulaResponse(BaseModel):
    """标准答案样本试算结果响应。"""

    model_config = ConfigDict(extra="forbid")

    formula_version_id: UUID
    definition_hash: str
    all_metrics_confirmed: bool
    all_expectations_passed: bool
    trial_passed: bool
    status: AssessmentFormulaVersionStatus
    row_version: int
    tolerance: float
    comparisons: list[TrialRunEmployeeComparison]
    run_result: AssessmentRunResult


class FormulaMetricFieldChange(BaseModel):
    """单个指标的字段级变化明细。"""

    model_config = ConfigDict(extra="forbid")

    field: str
    before: JsonValue
    after: JsonValue


class FormulaMetricDiffItem(BaseModel):
    """单个指标与基线版本对比条目。"""

    model_config = ConfigDict(extra="forbid")

    metric_code: str
    metric_name: str
    change_type: Literal["added", "removed", "modified", "unchanged"]
    changed_fields: list[FormulaMetricFieldChange] = Field(default_factory=list)


class FormulaDiffResponse(BaseModel):
    """考核公式版本自动对比差异响应。"""

    model_config = ConfigDict(extra="forbid")

    formula_version_id: UUID
    effective_month: str
    baseline_version_id: UUID | None = None
    baseline_effective_month: str | None = None
    baseline_version_no: int | None = None
    added_count: int = Field(ge=0)
    removed_count: int = Field(ge=0)
    modified_count: int = Field(ge=0)
    unchanged_count: int = Field(ge=0)
    items: list[FormulaMetricDiffItem]


class RequestFormulaPublishRequest(BaseModel):
    """发起考核公式发布双人高危审批请求体。"""

    model_config = ConfigDict(extra="forbid")

    expected_row_version: int = Field(ge=1, description="公式版本乐观锁版本号")
    reason: str = Field(min_length=1, max_length=200, description="申请发布原因说明（1–200 字）")


class CreateFormulaRevisionRequest(BaseModel):
    """基于已发布或已被替代公式新建修订版本（version_no + 1）请求体。"""

    model_config = ConfigDict(extra="forbid")

    source_file_id: UUID | None = Field(default=None, description="可选绑定新的暂存考核方案文档编号")


class AssessmentFormulaVersionItem(BaseModel):
    """考核公式版本详情视图。"""

    model_config = ConfigDict(extra="forbid")

    id: UUID
    scheme_id: UUID
    effective_month: str
    version_no: int
    status: AssessmentFormulaVersionStatus
    source_file_id: UUID | None = None
    data_source_id: UUID | None = None
    formula_definition: FormulaDefinition | None = None
    definition_hash: str | None = None
    confirmed_metric_codes: list[str]
    metric_confirmations: list[MetricConfirmationItem] = Field(default_factory=list)
    all_metrics_confirmed: bool
    trial_passed: bool
    trial_passed_hash: str | None = None
    trial_summary: dict[str, JsonValue] | None = None
    extraction_error: str | None = None
    published_at: datetime | None = None
    published_by_name: str | None = None
    published_approval_id: UUID | None = None
    pending_approval_id: UUID | None = None
    row_version: int
    created_by_employee_id: UUID
    created_at: datetime
    updated_at: datetime


class AssessmentFormulaVersionListResponse(BaseModel):
    """考核方案下公式版本列表响应。"""

    model_config = ConfigDict(extra="forbid")

    scheme_id: UUID
    items: list[AssessmentFormulaVersionItem]
    total: int = Field(ge=0)


class AssessmentRunSchemeOption(BaseModel):
    """计算批次页与发起计算弹窗可用的考核方案选项。"""

    model_config = ConfigDict(extra="forbid")

    id: UUID = Field(description="考核方案编号")
    code: str = Field(description="考核方案编码")
    name: str = Field(description="考核方案名称")
    status: AssessmentSchemeStatus = Field(description="方案状态")
    fetch_configured: bool = Field(description="是否已配置取数数据源与只读 SQL")
    latest_published_effective_month: str | None = Field(
        default=None,
        description="最新已发布公式生效月份（YYYY-MM）",
    )
    latest_published_version_no: int | None = Field(
        default=None,
        description="最新已发布公式版本号",
    )


class AssessmentRunSchemeOptionsResponse(BaseModel):
    """发起计算与筛选可用的考核方案选项清单。"""

    model_config = ConfigDict(extra="forbid")

    items: list[AssessmentRunSchemeOption]


class LaunchAssessmentRunRequest(BaseModel):
    """发起月度考核正式计算请求体。"""

    model_config = ConfigDict(extra="forbid")

    scheme_id: UUID = Field(description="考核方案编号")
    assessment_month: str = Field(pattern=EFFECTIVE_MONTH_PATTERN, description="考核月份（YYYY-MM）")


class AssessmentRunFetchConfigSnapshot(BaseModel):
    """计算批次发起时固化的方案取数配置快照。"""

    model_config = ConfigDict(extra="forbid")

    data_source_id: UUID = Field(description="业务数据源编号")
    data_source_code: str = Field(description="业务数据源编码")
    data_source_name: str = Field(description="业务数据源名称")
    fetch_sql: str = Field(description="只读取数 SQL 快照")
    fetch_sql_sha256: str = Field(description="取数 SQL SHA-256 摘要")


class ListAssessmentRunsQuery(BaseModel):
    """分页查询计算批次列表入参。"""

    model_config = ConfigDict(extra="forbid")

    scheme_id: UUID | None = None
    assessment_month: str | None = Field(default=None, pattern=EFFECTIVE_MONTH_PATTERN)
    status: AssessmentRunBatchStatus | None = None
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=20, ge=1, le=200)


class AssessmentRunBatchItem(BaseModel):
    """月度考核计算批次列表条目视图。"""

    model_config = ConfigDict(extra="forbid")

    id: UUID = Field(description="计算批次编号")
    scheme_id: UUID = Field(description="所属考核方案编号")
    scheme_code: str = Field(description="考核方案编码")
    scheme_name: str = Field(description="考核方案名称")
    assessment_month: str = Field(description="计算考核月份（YYYY-MM）")
    formula_version_id: UUID = Field(description="所用已发布公式版本编号")
    formula_effective_month: str = Field(description="所用公式版本生效月份（YYYY-MM）")
    formula_version_no: int = Field(ge=1, description="所用公式版本号")
    status: AssessmentRunBatchStatus = Field(description="计算批次状态")
    is_current: bool = Field(description="是否为当前生效批次")
    input_row_count: int | None = Field(default=None, ge=0, description="输入快照行数")
    input_snapshot_sha256: str | None = Field(default=None, description="输入快照 SHA-256 摘要")
    issue_count: int = Field(ge=0, description="校验或失败问题条数")
    error_message: str | None = Field(default=None, description="失败中文摘要说明")
    stage_timings_ms: dict[str, int] = Field(default_factory=dict, description="各执行阶段耗时（毫秒）")
    initiated_by_employee_id: UUID = Field(description="发起人员工编号")
    initiator_name: str = Field(description="发起人显示姓名")
    task_business_op_id: UUID = Field(description="关联异步任务操作编号")
    progress_current: int = Field(default=0, ge=0, description="当前阶段进度值")
    progress_total: int = Field(default=4, ge=1, description="总阶段进度值")
    stage_label: str | None = Field(default=None, description="当前阶段中文描述")
    started_at: datetime | None = Field(default=None, description="后台开始执行时间")
    completed_at: datetime | None = Field(default=None, description="完成或失败时间")
    created_at: datetime = Field(description="批次发起时间")
    updated_at: datetime = Field(description="最近更新时间")


class AssessmentRunBatchDetail(AssessmentRunBatchItem):
    """月度考核计算批次详情视图（含取数快照、输入快照路径与完整结构化校验问题清单）。"""

    fetch_config_snapshot: AssessmentRunFetchConfigSnapshot = Field(description="发起时固化的取数配置快照")
    input_snapshot_storage_key: str | None = Field(default=None, description="租户命名空间内输入快照存储键")
    validation_issues: list[InputValidationIssue] = Field(
        default_factory=list,
        description="结构化中文输入校验与计算问题清单",
    )


class AssessmentRunBatchListResponse(BaseModel):
    """月度考核计算批次分页列表响应。"""

    model_config = ConfigDict(extra="forbid")

    items: list[AssessmentRunBatchItem]
    total: int = Field(ge=0)
    page: int = Field(ge=1)
    page_size: int = Field(ge=1)


AssessmentResultSortBy = Literal["rank", "total_score", "employee_no", "employee_name"]
AssessmentResultSortOrder = Literal["asc", "desc"]


class ListAssessmentResultsQuery(BaseModel):
    """分页查询月度考核结果入参（经统一数据范围引擎按固化部门过滤）。"""

    model_config = ConfigDict(extra="forbid")

    scheme_id: UUID | None = None
    assessment_month: str | None = Field(default=None, pattern=EFFECTIVE_MONTH_PATTERN)
    batch_id: UUID | None = None
    department_id: UUID | None = None
    keyword: str | None = Field(default=None, max_length=64)
    min_score: float | None = None
    max_score: float | None = None
    sort_by: AssessmentResultSortBy = "rank"
    sort_order: AssessmentResultSortOrder = "asc"
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=20, ge=1, le=200)


class AssessmentResultMetricSummary(BaseModel):
    """单条考核结果中单个指标的摘要得分（完整原始值与计算过程由 #215 得分下钻接口提供）。"""

    model_config = ConfigDict(extra="forbid")

    metric_code: str = Field(description="指标编码")
    metric_name: str = Field(description="指标中文名称")
    final_metric_score: float = Field(description="最终分项得分")
    weight: float = Field(description="指标权重")
    weighted_score: float = Field(description="加权得分")


class AssessmentResultBatchSummary(BaseModel):
    """结果查询命中的计算批次摘要元数据。"""

    model_config = ConfigDict(extra="forbid")

    id: UUID = Field(description="计算批次编号")
    scheme_id: UUID = Field(description="所属考核方案编号")
    scheme_code: str = Field(description="考核方案编码")
    scheme_name: str = Field(description="考核方案名称")
    assessment_month: str = Field(description="考核月份（YYYY-MM）")
    formula_version_id: UUID = Field(description="所用已发布公式版本编号")
    formula_effective_month: str = Field(description="公式生效月份（YYYY-MM）")
    formula_version_no: int = Field(ge=1, description="公式版本号")
    is_current: bool = Field(description="是否为该方案该月份当前生效批次")
    completed_at: datetime | None = Field(default=None, description="计算完成时间")
    created_at: datetime = Field(description="批次创建时间")


class AssessmentEmployeeTrendPoint(BaseModel):
    """员工单月考核得分趋势点（按当前生效批次与调用人数据范围严格过滤）。"""

    model_config = ConfigDict(extra="forbid")

    assessment_month: str = Field(description="考核月份（YYYY-MM）")
    total_score: float = Field(description="该月当前生效批次综合总分")


class AssessmentResultItem(BaseModel):
    """单条月度考核结果列表视图（员工姓名、工号与部门均取计算时固化快照，敏感字段经统一字段策略处理）。"""

    model_config = ConfigDict(extra="forbid")

    id: UUID = Field(description="考核结果记录编号")
    batch_id: UUID = Field(description="所属计算批次编号")
    is_current_batch: bool = Field(description="所属批次是否为当前生效批次")
    scheme_id: UUID = Field(description="所属考核方案编号")
    scheme_code: str = Field(description="考核方案编码")
    scheme_name: str = Field(description="考核方案名称")
    assessment_month: str = Field(description="考核月份（YYYY-MM）")
    formula_version_id: UUID = Field(description="所用已发布公式版本编号")
    formula_effective_month: str = Field(description="所用公式生效月份（YYYY-MM）")
    formula_version_no: int = Field(ge=1, description="所用公式版本号")
    employee_id: UUID = Field(description="员工编号")
    employee_no: str = Field(description="计算时固化的员工工号")
    employee_name: str = Field(description="计算时固化的员工姓名")
    employee_phone: str | None = Field(
        default=None,
        description="员工手机号（按固化部门域经统一字段策略处理：明文/脱敏/隐藏）",
    )
    employee_phone_level: FieldPolicyLevel = Field(description="手机号字段策略生效级别（plain / mask / hide）")
    department_id: UUID = Field(description="计算时固化的主部门编号（用于数据范围判定）")
    department_name: str = Field(description="计算时固化的主部门名称")
    total_score: float = Field(description="综合总分")
    rank: int = Field(ge=1, description="批次内全员排名")
    department_rank: int = Field(ge=1, description="批次内固化部门排名")
    metric_count: int = Field(ge=0, description="参评指标数量")
    metric_summaries: list[AssessmentResultMetricSummary] = Field(
        default_factory=list,
        description="逐指标摘要得分清单",
    )
    recent_trend: list[AssessmentEmployeeTrendPoint] = Field(
        default_factory=list,
        description="该员工在同一方案下截至当前月份的近 6 个月当前生效批次得分序列（按月升序，逐月受数据范围过滤）",
    )
    calculated_at: datetime = Field(description="结果计算落库时间")


class AssessmentResultListResponse(BaseModel):
    """月度考核结果分页查询响应。"""

    model_config = ConfigDict(extra="forbid")

    items: list[AssessmentResultItem]
    total: int = Field(ge=0)
    page: int = Field(ge=1)
    page_size: int = Field(ge=1)
    active_batch: AssessmentResultBatchSummary | None = Field(
        default=None,
        description="当前查询锁定或默认命中的单一批次摘要（跨多批次或无可见数据时为空）",
    )


class AssessmentResultSchemeOption(BaseModel):
    """考核结果页可选考核方案选项（仅含调用人数据范围内有可见结果的方案）。"""

    model_config = ConfigDict(extra="forbid")

    id: UUID = Field(description="考核方案编号")
    code: str = Field(description="考核方案编码")
    name: str = Field(description="考核方案名称")


class AssessmentResultDepartmentOption(BaseModel):
    """考核结果页可选固化部门选项（仅含调用人数据范围内有可见结果的部门）。"""

    model_config = ConfigDict(extra="forbid")

    department_id: UUID = Field(description="计算时固化的部门编号")
    department_name: str = Field(description="计算时固化的部门名称")


class AssessmentResultBatchOption(BaseModel):
    """考核结果页可选计算批次选项（用于当前生效批次与历史批次切换）。"""

    model_config = ConfigDict(extra="forbid")

    id: UUID = Field(description="计算批次编号")
    scheme_id: UUID = Field(description="所属考核方案编号")
    scheme_code: str = Field(description="考核方案编码")
    scheme_name: str = Field(description="考核方案名称")
    assessment_month: str = Field(description="考核月份（YYYY-MM）")
    formula_version_id: UUID = Field(description="所用公式版本编号")
    formula_effective_month: str = Field(description="公式生效月份（YYYY-MM）")
    formula_version_no: int = Field(ge=1, description="公式版本号")
    is_current: bool = Field(description="是否为当前生效批次")
    visible_row_count: int = Field(ge=0, description="当前调用人数据范围内可见的结果人数")
    completed_at: datetime | None = Field(default=None, description="计算完成时间")
    created_at: datetime = Field(description="批次创建时间")


class AssessmentResultOptionsResponse(BaseModel):
    """考核结果查询页筛选联动选项（受 assessment:result:read 与数据范围过滤）。"""

    model_config = ConfigDict(extra="forbid")

    schemes: list[AssessmentResultSchemeOption] = Field(default_factory=list, description="可选考核方案清单")
    months: list[str] = Field(default_factory=list, description="可选考核月份清单（YYYY-MM 降序）")
    batches: list[AssessmentResultBatchOption] = Field(default_factory=list, description="可选成功计算批次清单")
    departments: list[AssessmentResultDepartmentOption] = Field(default_factory=list, description="可选固化部门清单")


class AssessmentResultRawInputValue(BaseModel):
    """指标关联的单个原始输入字段与中文展示名称。"""

    model_config = ConfigDict(extra="forbid")

    column_name: str = Field(description="输入宽表列名")
    label: str = Field(description="字段中文展示名称（取自公式 inputs 声明，缺失时回退列名）")
    value: float | int | str | None = Field(default=None, description="计算时快照中的原始输入值")


class AssessmentResultCalculationStep(BaseModel):
    """指标单个算子计算步骤的中文过程说明与中间结果。"""

    model_config = ConfigDict(extra="forbid")

    step_no: int = Field(ge=1, description="步骤序号（从 1 开始）")
    op: str = Field(
        description="算子类型（ratio / achievement_rate / piecewise_score / cap_floor / adjustment / custom）"
    )
    op_label: str = Field(description="算子中文名称")
    description: str = Field(description="包含实际输入与中间结果的可读简体中文计算说明")
    input_value: float | None = Field(default=None, description="本步输入数值（首步基于原始列计算时为空）")
    output_value: float | None = Field(default=None, description="本步输出数值（无法本地重放自定义算子时为空）")


class AssessmentResultMetricDetail(BaseModel):
    """单条考核结果中单个指标的完整下钻明细（原始值、达成率、未封顶得分、最终得分、权重、加权分与中文计算步骤）。"""

    model_config = ConfigDict(extra="forbid")

    metric_code: str = Field(description="指标编码")
    metric_name: str = Field(description="指标中文名称")
    raw_values: dict[str, float | int | str | None] = Field(
        default_factory=dict,
        description="该指标关联的原始输入字段键值映射",
    )
    raw_inputs: list[AssessmentResultRawInputValue] = Field(
        default_factory=list,
        description="带中文标签的原始输入值有序清单",
    )
    achievement_rate: float | None = Field(default=None, description="中间达成率或占比（未涉及时为空）")
    unclamped_score: float = Field(description="封顶保底裁剪前的得分")
    final_metric_score: float = Field(description="应用全部算子并按精度舍入后的最终分项得分")
    weight: float = Field(description="该指标权重")
    weighted_score: float = Field(description="该指标贡献的加权得分")
    source_excerpt: str | None = Field(default=None, description="考核方案原文出处摘录")
    calculation_steps: list[AssessmentResultCalculationStep] = Field(
        default_factory=list,
        description="逐算子中文计算步骤说明清单",
    )


class AssessmentResultFormulaVersionInfo(BaseModel):
    """考核结果所依据的已发布公式版本追溯信息。"""

    model_config = ConfigDict(extra="forbid")

    formula_version_id: UUID = Field(description="公式版本编号")
    version_no: int = Field(ge=1, description="公式版本号")
    effective_month: str = Field(description="公式生效月份（YYYY-MM）")
    published_at: datetime | None = Field(default=None, description="公式审批发布时间")
    formula_sha256: str | None = Field(default=None, description="公式定义规范化 SHA-256 摘要")
    formula_name: str | None = Field(default=None, description="公式定义名称")
    precision_scale: int = Field(default=2, ge=0, le=6, description="小数保留位数")
    normalize_weights: bool = Field(default=False, description="总分汇总是否按权重之和归一化")
    min_total_score: float | None = Field(default=None, description="总分保底值（未设时为空）")
    max_total_score: float | None = Field(default=None, description="总分封顶值（未设时为空）")


class AssessmentResultInputSnapshotInfo(BaseModel):
    """考核结果对应计算批次的输入快照追溯信息。"""

    model_config = ConfigDict(extra="forbid")

    input_snapshot_storage_key: str | None = Field(default=None, description="租户命名空间内输入快照存储键")
    input_snapshot_sha256: str | None = Field(default=None, description="输入快照 Parquet SHA-256 校验摘要")
    input_row_count: int | None = Field(default=None, ge=0, description="输入快照总行数")


class AssessmentResultDetail(BaseModel):
    """单条月度考核结果得分下钻明细（逐指标计算步骤、公式版本与输入快照追溯；受数据范围与字段策略约束）。"""

    model_config = ConfigDict(extra="forbid")

    id: UUID = Field(description="考核结果记录编号")
    batch_id: UUID = Field(description="所属计算批次编号")
    is_current_batch: bool = Field(description="所属批次是否为当前生效批次")
    scheme_id: UUID = Field(description="所属考核方案编号")
    scheme_code: str = Field(description="考核方案编码")
    scheme_name: str = Field(description="考核方案名称")
    assessment_month: str = Field(description="考核月份（YYYY-MM）")
    employee_id: UUID = Field(description="员工编号")
    employee_no: str = Field(description="计算时固化的员工工号")
    employee_name: str = Field(description="计算时固化的员工姓名")
    employee_phone: str | None = Field(
        default=None,
        description="员工手机号（按固化部门域经统一字段策略处理：明文/脱敏/隐藏）",
    )
    employee_phone_level: FieldPolicyLevel = Field(description="手机号字段策略生效级别（plain / mask / hide）")
    department_id: UUID = Field(description="计算时固化的主部门编号（用于数据范围判定）")
    department_name: str = Field(description="计算时固化的主部门名称")
    total_score: float = Field(description="综合总分")
    rank: int = Field(ge=1, description="批次内全员排名")
    department_rank: int = Field(ge=1, description="批次内固化部门排名")
    calculated_at: datetime = Field(description="结果计算落库时间")
    batch_completed_at: datetime | None = Field(default=None, description="计算批次完成时间")
    formula_version: AssessmentResultFormulaVersionInfo = Field(description="所用公式版本追溯信息")
    input_snapshot: AssessmentResultInputSnapshotInfo = Field(description="输入快照追溯信息")
    metrics: list[AssessmentResultMetricDetail] = Field(
        default_factory=list,
        description="逐指标下钻明细与中文计算步骤清单",
    )


AssessmentScoreBucketKey = Literal[
    "lt_10",
    "10_19",
    "20_29",
    "30_39",
    "40_49",
    "50_59",
    "60_69",
    "70_79",
    "80_89",
    "90_100",
    "gt_100",
]


class AssessmentDashboardOptionsResponse(BaseModel):
    """考核看板筛选联动选项（受 assessment:dashboard:read 与数据范围过滤）。"""

    model_config = ConfigDict(extra="forbid")

    schemes: list[AssessmentResultSchemeOption] = Field(default_factory=list, description="可选考核方案清单")
    months: list[str] = Field(default_factory=list, description="可选考核月份清单（YYYY-MM 降序）")
    default_scheme_id: UUID | None = Field(default=None, description="默认推荐选中的考核方案编号")
    default_month: str | None = Field(default=None, description="默认推荐选中的最新考核月份（YYYY-MM）")


class AssessmentDashboardKpiSummary(BaseModel):
    """考核看板核心指标汇总与上月环比增量（在调用人数据范围内基于当前生效批次计算）。"""

    model_config = ConfigDict(extra="forbid")

    participant_count: int | None = Field(ge=0, description="参评人数，小样本时隐藏")
    avg_score: float | None = Field(default=None, description="平均分")
    median_score: float | None = Field(default=None, description="中位数")
    max_score: float | None = Field(default=None, description="最高分")
    min_score: float | None = Field(default=None, description="最低分")
    previous_month: str | None = Field(default=None, description="环比对照的上月月份（YYYY-MM）")
    previous_participant_count: int | None = Field(default=None, ge=0, description="上月参评人数")
    participant_count_delta: int | None = Field(default=None, description="参评人数较上月变化")
    previous_avg_score: float | None = Field(default=None, description="上月平均分")
    avg_score_delta: float | None = Field(default=None, description="平均分较上月变化")
    previous_median_score: float | None = Field(default=None, description="上月中位数")
    median_score_delta: float | None = Field(default=None, description="中位数较上月变化")
    previous_max_score: float | None = Field(default=None, description="上月最高分")
    max_score_delta: float | None = Field(default=None, description="最高分较上月变化")
    previous_min_score: float | None = Field(default=None, description="上月最低分")
    min_score_delta: float | None = Field(default=None, description="最低分较上月变化")


class AssessmentDashboardScoreBucket(BaseModel):
    """得分分布 10 分一档统计桶（<60 / 60–69 / 70–79 / 80–89 / 90–100 / >100，完整无间隙覆盖全部实数得分）。"""

    model_config = ConfigDict(extra="forbid")

    key: AssessmentScoreBucketKey = Field(description="分档稳定标识")
    label: str = Field(description="分档中文展示标签")
    min_score: float | None = Field(default=None, description="区间下界（不含或含见档位口径，首档为空）")
    max_score: float | None = Field(default=None, description="区间上界（末档为空）")
    count: int = Field(ge=0, description="落入该分档的参评人数")
    ratio: float = Field(ge=0.0, le=1.0, description="该分档人数占当月参评总人数比例（0~1）")


class AssessmentDashboardDepartmentAverage(BaseModel):
    """固化部门平均分对比条目（按平均分降序）。"""

    model_config = ConfigDict(extra="forbid")

    department_id: UUID = Field(description="计算时固化的部门编号")
    department_name: str = Field(description="计算时固化的部门名称")
    participant_count: int = Field(ge=0, description="该部门参评人数")
    avg_score: float = Field(description="该部门平均分")
    max_score: float = Field(description="该部门最高分")
    min_score: float = Field(description="该部门最低分")


class AssessmentDashboardMonthlyTrendPoint(BaseModel):
    """近 12 个月方案平均分趋势节点（逐月严格按调用人数据范围与当前生效批次计算）。"""

    model_config = ConfigDict(extra="forbid")

    assessment_month: str = Field(description="考核月份（YYYY-MM）")
    avg_score: float = Field(description="当月平均分")
    median_score: float = Field(description="当月中位数")
    participant_count: int = Field(ge=0, description="当月参评人数")


class AssessmentDashboardResponse(BaseModel):
    """考核看板聚合响应（KPI 汇总与环比、得分分布、部门平均分对比、近 12 个月趋势）。"""

    model_config = ConfigDict(extra="forbid")

    suppressed: bool = Field(default=False, description="当月总体受小样本保护")
    protected_months: list[str] = Field(default_factory=list, description="趋势图中受小样本保护的月份")
    protected_sections: list[Literal["distribution", "departments", "trend", "comparison"]] = Field(
        default_factory=list, description="已隐藏部分或全部统计的区域"
    )
    has_data: bool = Field(description="所选方案与月份在调用人数据范围内是否存在当前生效批次数据")
    scheme_id: UUID | None = Field(default=None, description="考核方案编号")
    scheme_code: str | None = Field(default=None, description="考核方案编码")
    scheme_name: str | None = Field(default=None, description="考核方案名称")
    assessment_month: str | None = Field(default=None, description="考核月份（YYYY-MM）")
    batch: AssessmentResultBatchSummary | None = Field(default=None, description="当月命中的当前生效计算批次摘要")
    kpi: AssessmentDashboardKpiSummary = Field(description="核心指标汇总与较上月环比增量")
    score_distribution: list[AssessmentDashboardScoreBucket] = Field(
        default_factory=list,
        description="得分分布（每 10 分一档，无数据时为空列表）",
    )
    department_averages: list[AssessmentDashboardDepartmentAverage] = Field(
        default_factory=list,
        description="各固化部门平均分对比（按平均分降序，无数据时为空列表）",
    )
    monthly_trend: list[AssessmentDashboardMonthlyTrendPoint] = Field(
        default_factory=list,
        description="截至当前月份近 12 个月平均分趋势（按月升序，无数据时为空列表）",
    )


class CreateAssessmentResultExportRequest(BaseModel):
    """发起月度考核结果正式导出请求体（筛选、排序与分页参数与结果列表完全同源）。"""

    model_config = ConfigDict(extra="forbid")

    scope: ExportScope = Field(
        description="导出范围：current_page（当前页中同时具导出权的行）或 all_filtered（当前筛选全部同时具导出权的行）",
    )
    query: ListAssessmentResultsQuery = Field(
        default_factory=ListAssessmentResultsQuery,
        description="与 listAssessmentResults 完全相同的筛选、排序、page 与 page_size 参数",
    )


__all__ = [
    "ASSESSMENT_EXTRACT_FORMULA_TASK_NAME",
    "ASSESSMENT_RUN_EXECUTE_TASK_NAME",
    "SCHEME_CODE_PATTERN",
    "XLSX_MEDIA_TYPE",
    "ApprovalDetail",
    "AssessmentCollaboratorInput",
    "AssessmentCollaboratorItem",
    "AssessmentCollaboratorsResponse",
    "AssessmentDashboardDepartmentAverage",
    "AssessmentDashboardKpiSummary",
    "AssessmentDashboardMonthlyTrendPoint",
    "AssessmentDashboardOptionsResponse",
    "AssessmentDashboardResponse",
    "AssessmentDashboardScoreBucket",
    "AssessmentEmployeeTrendPoint",
    "AssessmentExtractFormulaPayload",
    "AssessmentFetchRequiredColumn",
    "AssessmentFormulaVersionItem",
    "AssessmentFormulaVersionListResponse",
    "AssessmentFormulaVersionStatus",
    "AssessmentResultBatchOption",
    "AssessmentResultBatchSummary",
    "AssessmentResultCalculationStep",
    "AssessmentResultDepartmentOption",
    "AssessmentResultDetail",
    "AssessmentResultFormulaVersionInfo",
    "AssessmentResultInputSnapshotInfo",
    "AssessmentResultItem",
    "AssessmentResultListResponse",
    "AssessmentResultMetricDetail",
    "AssessmentResultMetricSummary",
    "AssessmentResultOptionsResponse",
    "AssessmentResultRawInputValue",
    "AssessmentResultSchemeOption",
    "AssessmentResultSortBy",
    "AssessmentResultSortOrder",
    "AssessmentRunBatchDetail",
    "AssessmentRunBatchItem",
    "AssessmentRunBatchListResponse",
    "AssessmentRunBatchStatus",
    "AssessmentRunExecutePayload",
    "AssessmentRunFetchConfigSnapshot",
    "AssessmentRunSchemeOption",
    "AssessmentRunSchemeOptionsResponse",
    "AssessmentSchemeFetchConfigResponse",
    "AssessmentSchemeItem",
    "AssessmentSchemeListResponse",
    "AssessmentSchemeStatus",
    "AssessmentScoreBucketKey",
    "ConfirmFormulaMetricsRequest",
    "CreateAssessmentResultExportRequest",
    "CreateAssessmentSchemeRequest",
    "CreateFormulaRevisionRequest",
    "CreateFormulaVersionRequest",
    "ExportJobResponse",
    "ExportJobStatus",
    "ExportScope",
    "FetchPreviewColumn",
    "FormulaDiffResponse",
    "FormulaMetricDiffItem",
    "FormulaMetricFieldChange",
    "InputValidationIssue",
    "LaunchAssessmentRunRequest",
    "ListAssessmentResultsQuery",
    "ListAssessmentRunsQuery",
    "ListAssessmentSchemesQuery",
    "MetricConfirmationItem",
    "PreviewAssessmentFetchRequest",
    "PreviewAssessmentFetchResponse",
    "RequestFormulaPublishRequest",
    "TrialRunEmployeeComparison",
    "TrialRunExpectation",
    "TrialRunExpectedMetricScore",
    "TrialRunFormulaRequest",
    "TrialRunFormulaResponse",
    "TrialRunMetricComparison",
    "TriggerFormulaExtractionRequest",
    "TriggerFormulaExtractionResponse",
    "UpdateAssessmentCollaboratorsRequest",
    "UpdateAssessmentSchemeFetchConfigRequest",
    "UpdateAssessmentSchemeRequest",
    "UpdateFormulaDraftRequest",
]
