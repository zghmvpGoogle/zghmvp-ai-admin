import {
  AssessmentFormulaVersionStatus,
  AssessmentSchemeStatus,
  ObjectGrantAccessLevel,
  ObjectGrantGranteeType,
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
