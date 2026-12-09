import {
  AchievementRateStepDirection,
  AdjustmentStepOperation,
  AssessmentFormulaVersionStatus,
  AssessmentSchemeStatus,
  FormulaMetricDiffItemChangeType,
  ObjectGrantAccessLevel,
  ObjectGrantGranteeType,
  PiecewiseScoreStepMode,
} from '@/api/generated/model'
import type { ProChipColor, ProStatusTone } from '@/components/common/ProChip'
import type { ProSelectOption } from '@/components/common/ProSelect'

export const ASSESSMENT_PERMISSIONS = {
  schemeRead: 'assessment:scheme:read',
  schemeManage: 'assessment:scheme:manage',
  formulaEdit: 'assessment:formula:edit',
  formulaPublishRequest: 'assessment:formula:publish_request',
  dataSourceRead: 'assessment:data_source:read',
  departmentRead: 'org:department:read',
  employeeRead: 'user:employee:read',
} as const

export const ASSESSMENT_DEFAULT_PAGE = 1
export const ASSESSMENT_DEFAULT_PAGE_SIZE = 20
export const ASSESSMENT_PAGE_SIZE_OPTIONS = [10, 20, 50, 100] as const

export const ASSESSMENT_SCHEME_STATUS_META: Readonly<
  Record<AssessmentSchemeStatus, { label: string; tone: ProStatusTone }>
> = {
  [AssessmentSchemeStatus.active]: { label: '生效中', tone: 'success' },
  [AssessmentSchemeStatus.archived]: { label: '已归档', tone: 'muted' },
}

export const ASSESSMENT_SCHEME_STATUS_FILTER_OPTIONS: readonly ProSelectOption[] = [
  { value: '', label: '全部状态' },
  { value: AssessmentSchemeStatus.active, label: '生效中' },
  { value: AssessmentSchemeStatus.archived, label: '已归档' },
]

export const ASSESSMENT_SCHEME_STATUS_EDIT_OPTIONS: readonly ProSelectOption[] = [
  { value: AssessmentSchemeStatus.active, label: '生效中' },
  { value: AssessmentSchemeStatus.archived, label: '已归档' },
]

export const FORMULA_VERSION_STATUS_META: Readonly<
  Record<AssessmentFormulaVersionStatus, { label: string; tone: ProStatusTone; chipColor: ProChipColor }>
> = {
  [AssessmentFormulaVersionStatus.draft]: { label: '草稿', tone: 'muted', chipColor: 'default' },
  [AssessmentFormulaVersionStatus.extracting]: { label: 'AI 提取中', tone: 'accent', chipColor: 'accent' },
  [AssessmentFormulaVersionStatus.pending_confirmation]: {
    label: '待逐条确认',
    tone: 'warning',
    chipColor: 'warning',
  },
  [AssessmentFormulaVersionStatus.ready_for_approval]: { label: '待发起审批', tone: 'accent', chipColor: 'accent' },
  [AssessmentFormulaVersionStatus.pending_approval]: { label: '审批中', tone: 'warning', chipColor: 'warning' },
  [AssessmentFormulaVersionStatus.published]: { label: '已发布', tone: 'success', chipColor: 'success' },
  [AssessmentFormulaVersionStatus.superseded]: { label: '已被替代', tone: 'muted', chipColor: 'default' },
}

export const COLLABORATOR_GRANTEE_TYPE_LABELS: Readonly<Record<ObjectGrantGranteeType, string>> = {
  [ObjectGrantGranteeType.employee]: '员工',
  [ObjectGrantGranteeType.department]: '部门',
}

export const COLLABORATOR_GRANTEE_TYPE_OPTIONS: readonly ProSelectOption[] = [
  { value: ObjectGrantGranteeType.employee, label: '按员工' },
  { value: ObjectGrantGranteeType.department, label: '按部门' },
]

export const COLLABORATOR_ACCESS_LEVEL_META: Readonly<
  Record<ObjectGrantAccessLevel, { label: string; tone: ProChipColor }>
> = {
  [ObjectGrantAccessLevel.read]: { label: '只读', tone: 'default' },
  [ObjectGrantAccessLevel.edit]: { label: '可编辑', tone: 'accent' },
}

export const COLLABORATOR_ACCESS_LEVEL_OPTIONS: readonly ProSelectOption[] = [
  { value: ObjectGrantAccessLevel.read, label: '只读' },
  { value: ObjectGrantAccessLevel.edit, label: '可编辑' },
]

export const ASSESSMENT_DETAIL_TABS = {
  overview: 'overview',
  fetchConfig: 'fetch-config',
  collaborators: 'collaborators',
} as const

export type AssessmentDetailTab = (typeof ASSESSMENT_DETAIL_TABS)[keyof typeof ASSESSMENT_DETAIL_TABS]

export const ASSESSMENT_FETCH_MONTH_PARAMETER = '$effective_month'
export const ASSESSMENT_FETCH_PREVIEW_DEFAULT_LIMIT = 50
export const ASSESSMENT_FETCH_PREVIEW_DEFAULT_TIMEOUT_SECONDS = 10

export const ASSESSMENT_FETCH_PREVIEW_LIMIT_OPTIONS: readonly ProSelectOption[] = [
  { value: '20', label: '最多 20 行' },
  { value: '50', label: '最多 50 行' },
  { value: '100', label: '最多 100 行' },
  { value: '200', label: '最多 200 行' },
]

export const FORMULA_WORKBENCH_TABS = {
  confirm: 'confirm',
  diff: 'diff',
} as const

export type FormulaWorkbenchTab = (typeof FORMULA_WORKBENCH_TABS)[keyof typeof FORMULA_WORKBENCH_TABS]

export const FORMULA_DOCUMENT_ACCEPTED_TYPES = ['.txt', '.md', '.csv', '.xlsx', '.docx'] as const
export const FORMULA_EXTRACT_TASK_KIND = 'assessments.extract_formula'
export const FORMULA_EXTRACTION_POLL_INTERVAL_MS = 2_500

export const FORMULA_DIFF_CHANGE_META: Readonly<
  Record<FormulaMetricDiffItemChangeType, { label: string; chipColor: ProChipColor; description: string }>
> = {
  [FormulaMetricDiffItemChangeType.added]: {
    label: '新增',
    chipColor: 'success',
    description: '较上月基线版本新增的指标',
  },
  [FormulaMetricDiffItemChangeType.removed]: {
    label: '已取消',
    chipColor: 'danger',
    description: '上月基线版本包含、本月已取消的指标',
  },
  [FormulaMetricDiffItemChangeType.modified]: {
    label: '已修改',
    chipColor: 'warning',
    description: '指标定义存在字段级变更',
  },
  [FormulaMetricDiffItemChangeType.unchanged]: {
    label: '未变更',
    chipColor: 'default',
    description: '与上月基线版本完全一致',
  },
}

export const FORMULA_DIFF_FIELD_LABELS: Readonly<Record<string, string>> = {
  name: '指标名称',
  weight: '指标权重',
  input_columns: '追踪输入列',
  steps: '算子计算步骤',
  precision_scale: '小数精度',
  source_excerpt: '方案原文出处',
}

export type OperatorStepKind = 'ratio' | 'achievement_rate' | 'piecewise_score' | 'cap_floor' | 'adjustment' | 'custom'

export const OPERATOR_STEP_LABELS: Readonly<Record<OperatorStepKind, string>> = {
  ratio: '占比计算',
  achievement_rate: '达成率计算',
  piecewise_score: '分段打分',
  cap_floor: '封顶保底',
  adjustment: '加减分调整',
  custom: '自定义算子',
}

export const OPERATOR_STEP_KIND_OPTIONS: readonly ProSelectOption[] = [
  { value: 'achievement_rate', label: '达成率计算（实际 / 目标）' },
  { value: 'ratio', label: '占比计算（分子 / 分母）' },
  { value: 'piecewise_score', label: '分段打分（阶梯 / 线性插值）' },
  { value: 'cap_floor', label: '封顶保底（分数上下限）' },
  { value: 'adjustment', label: '加减分调整（按列加减）' },
  { value: 'custom', label: '自定义算子' },
]

export const ACHIEVEMENT_DIRECTION_OPTIONS: readonly ProSelectOption[] = [
  { value: AchievementRateStepDirection.higher_is_better, label: '正向指标（越高越好）' },
  { value: AchievementRateStepDirection.lower_is_better, label: '逆向指标（越低越好）' },
]

export const PIECEWISE_MODE_OPTIONS: readonly ProSelectOption[] = [
  { value: PiecewiseScoreStepMode.step, label: '阶梯打分（step）' },
  { value: PiecewiseScoreStepMode.linear, label: '线性插值（linear）' },
]

export const ADJUSTMENT_OPERATION_OPTIONS: readonly ProSelectOption[] = [
  { value: AdjustmentStepOperation.add, label: '加分（add）' },
  { value: AdjustmentStepOperation.subtract, label: '减分（subtract）' },
]

export const PRECISION_SCALE_OPTIONS: readonly ProSelectOption[] = [
  { value: '', label: '继承公式默认精度' },
  { value: '0', label: '0 位小数（取整）' },
  { value: '1', label: '1 位小数' },
  { value: '2', label: '2 位小数' },
  { value: '3', label: '3 位小数' },
  { value: '4', label: '4 位小数' },
  { value: '5', label: '5 位小数' },
  { value: '6', label: '6 位小数' },
]
