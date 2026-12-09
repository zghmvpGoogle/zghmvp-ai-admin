"""租户考核方案、公式版本、对比差异、试算与发布审批接口契约模型（v2 Pack 5）。"""

from __future__ import annotations

from datetime import datetime
from typing import Final, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

from app.db.tenant.assessments import AssessmentFormulaVersionStatus, AssessmentSchemeStatus
from app.db.tenant.object_grants import ObjectGrantAccessLevel, ObjectGrantGranteeType
from app.engine.formulas.models import EFFECTIVE_MONTH_PATTERN, METRIC_CODE_PATTERN, FormulaDefinition
from app.engine.runner import AssessmentRunResult
from app.modules.approvals.schemas import ApprovalDetail
from app.tasks.dispatch import TenantTaskPayload

SCHEME_CODE_PATTERN: Final[str] = r"^[a-z][a-z0-9_-]{1,31}$"
ASSESSMENT_EXTRACT_FORMULA_TASK_NAME: Final[str] = "assessments.extract_formula"


class AssessmentExtractFormulaPayload(TenantTaskPayload):
    """考核方案 AI 结构化公式提取异步任务参数（v1）。"""

    formula_version_id: UUID = Field(description="目标考核公式版本编号")
    scheme_id: UUID = Field(description="所属考核方案编号")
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

    grants: list[AssessmentCollaboratorInput] = Field(
        default_factory=list,
        max_length=200,
        description="协作者授权清单",
    )


class AssessmentCollaboratorsResponse(BaseModel):
    """考核方案对象级协作者清单响应。"""

    model_config = ConfigDict(extra="forbid")

    scheme_id: UUID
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


__all__ = [
    "ASSESSMENT_EXTRACT_FORMULA_TASK_NAME",
    "SCHEME_CODE_PATTERN",
    "ApprovalDetail",
    "AssessmentCollaboratorInput",
    "AssessmentCollaboratorItem",
    "AssessmentCollaboratorsResponse",
    "AssessmentExtractFormulaPayload",
    "AssessmentFormulaVersionItem",
    "AssessmentFormulaVersionListResponse",
    "AssessmentFormulaVersionStatus",
    "AssessmentSchemeItem",
    "AssessmentSchemeListResponse",
    "AssessmentSchemeStatus",
    "ConfirmFormulaMetricsRequest",
    "CreateAssessmentSchemeRequest",
    "CreateFormulaRevisionRequest",
    "CreateFormulaVersionRequest",
    "FormulaDiffResponse",
    "FormulaMetricDiffItem",
    "FormulaMetricFieldChange",
    "ListAssessmentSchemesQuery",
    "MetricConfirmationItem",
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
    "UpdateAssessmentSchemeRequest",
    "UpdateFormulaDraftRequest",
]
