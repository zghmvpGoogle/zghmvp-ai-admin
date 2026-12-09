import {
  AssessmentRunBatchStatus,
  AssessmentSchemeStatus,
  ListAssessmentResultsSortBy,
  ListAssessmentResultsSortOrder,
  type GetAssessmentDashboardParams,
  type ListAssessmentResultsParams,
  type ListAssessmentRunsParams,
  type ListAssessmentSchemesParams,
} from '@/api/generated/model'
import {
  ASSESSMENT_DEFAULT_PAGE,
  ASSESSMENT_DEFAULT_PAGE_SIZE,
  ASSESSMENT_DETAIL_TABS,
  FORMULA_WORKBENCH_TABS,
  type AssessmentDetailTab,
  type FormulaWorkbenchTab,
} from '@/features/assessments/constants'

export interface AssessmentSchemesSearchParams {
  keyword?: string
  status?: AssessmentSchemeStatus
  department_id?: string
  page: number
  page_size: number
}

export interface AssessmentDashboardSearchParams {
  scheme_id?: string
  assessment_month?: string
}

export interface AssessmentSchemeDetailSearchParams {
  tab?: AssessmentDetailTab
}

export interface AssessmentFormulaWorkbenchSearchParams {
  tab?: FormulaWorkbenchTab
}

export interface AssessmentRunsSearchParams {
  scheme_id?: string
  assessment_month?: string
  status?: AssessmentRunBatchStatus
  batch_id?: string
  page: number
  page_size: number
}

export interface AssessmentDashboardSearchParams {
  scheme_id?: string
  assessment_month?: string
}

export interface AssessmentResultsSearchParams {
  scheme_id?: string
  assessment_month?: string
  batch_id?: string
  department_id?: string
  keyword?: string
  min_score?: number
  max_score?: number
  sort_by?: ListAssessmentResultsSortBy
  sort_order?: ListAssessmentResultsSortOrder
  page: number
  page_size: number
}

export interface AssessmentDashboardSearchParams {
  scheme_id?: string
  assessment_month?: string
}

const UUID_REGEX = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i
const YEAR_MONTH_REGEX = /^\d{4}-(0[1-9]|1[0-2])$/
const VALID_RUN_STATUSES = new Set<string>(Object.values(AssessmentRunBatchStatus))
const VALID_RESULT_SORT_BY = new Set<string>(Object.values(ListAssessmentResultsSortBy))
const VALID_RESULT_SORT_ORDER = new Set<string>(Object.values(ListAssessmentResultsSortOrder))

function parseFiniteNumber(value: unknown): number | undefined {
  if (typeof value === 'number' && Number.isFinite(value)) {
    return value
  }
  if (typeof value === 'string' && value.trim() !== '') {
    const parsed = Number(value.trim())
    if (Number.isFinite(parsed)) {
      return parsed
    }
  }
  return undefined
}

function parsePositiveInt(value: unknown, fallback: number): number {
  if (typeof value === 'number' && Number.isInteger(value) && value >= 1) {
    return value
  }
  if (typeof value === 'string' && /^\d+$/.test(value.trim())) {
    const parsed = Number.parseInt(value.trim(), 10)
    if (parsed >= 1) {
      return parsed
    }
  }
  return fallback
}

export function validateAssessmentSchemesSearchParams(raw: Record<string, unknown>): AssessmentSchemesSearchParams {
  const keyword = typeof raw.keyword === 'string' && raw.keyword.trim() ? raw.keyword.trim().slice(0, 64) : undefined
  const status: AssessmentSchemeStatus | undefined =
    raw.status === AssessmentSchemeStatus.active || raw.status === AssessmentSchemeStatus.archived
      ? raw.status
      : undefined
  const departmentId =
    typeof raw.department_id === 'string' && UUID_REGEX.test(raw.department_id.trim())
      ? raw.department_id.trim()
      : undefined

  return {
    ...(keyword ? { keyword } : {}),
    ...(status ? { status } : {}),
    ...(departmentId ? { department_id: departmentId } : {}),
    page: parsePositiveInt(raw.page, ASSESSMENT_DEFAULT_PAGE),
    page_size: parsePositiveInt(raw.page_size, ASSESSMENT_DEFAULT_PAGE_SIZE),
  }
}

export function toListAssessmentSchemesApiParams(search: AssessmentSchemesSearchParams): ListAssessmentSchemesParams {
  return {
    ...(search.keyword ? { keyword: search.keyword } : {}),
    ...(search.status ? { status: search.status } : {}),
    ...(search.department_id ? { department_id: search.department_id } : {}),
    page: search.page,
    page_size: search.page_size,
  }
}

export function validateAssessmentSchemeDetailSearchParams(
  raw: Record<string, unknown>,
): AssessmentSchemeDetailSearchParams {
  if (
    raw.tab === ASSESSMENT_DETAIL_TABS.overview ||
    raw.tab === ASSESSMENT_DETAIL_TABS.fetchConfig ||
    raw.tab === ASSESSMENT_DETAIL_TABS.collaborators
  ) {
    return { tab: raw.tab }
  }
  return {}
}

export function validateAssessmentFormulaWorkbenchSearchParams(
  raw: Record<string, unknown>,
): AssessmentFormulaWorkbenchSearchParams {
  if (
    raw.tab === FORMULA_WORKBENCH_TABS.confirm ||
    raw.tab === FORMULA_WORKBENCH_TABS.diff ||
    raw.tab === FORMULA_WORKBENCH_TABS.trial ||
    raw.tab === FORMULA_WORKBENCH_TABS.history
  ) {
    return { tab: raw.tab }
  }
  return {}
}

export function validateAssessmentRunsSearchParams(raw: Record<string, unknown>): AssessmentRunsSearchParams {
  const schemeId =
    typeof raw.scheme_id === 'string' && UUID_REGEX.test(raw.scheme_id.trim()) ? raw.scheme_id.trim() : undefined
  const assessmentMonth =
    typeof raw.assessment_month === 'string' && YEAR_MONTH_REGEX.test(raw.assessment_month.trim())
      ? raw.assessment_month.trim()
      : undefined
  const status =
    typeof raw.status === 'string' && VALID_RUN_STATUSES.has(raw.status)
      ? (raw.status as AssessmentRunBatchStatus)
      : undefined
  const batchId =
    typeof raw.batch_id === 'string' && UUID_REGEX.test(raw.batch_id.trim()) ? raw.batch_id.trim() : undefined

  return {
    ...(schemeId ? { scheme_id: schemeId } : {}),
    ...(assessmentMonth ? { assessment_month: assessmentMonth } : {}),
    ...(status ? { status } : {}),
    ...(batchId ? { batch_id: batchId } : {}),
    page: parsePositiveInt(raw.page, ASSESSMENT_DEFAULT_PAGE),
    page_size: parsePositiveInt(raw.page_size, ASSESSMENT_DEFAULT_PAGE_SIZE),
  }
}

export function toListAssessmentRunsApiParams(search: AssessmentRunsSearchParams): ListAssessmentRunsParams {
  return {
    ...(search.scheme_id ? { scheme_id: search.scheme_id } : {}),
    ...(search.assessment_month ? { assessment_month: search.assessment_month } : {}),
    ...(search.status ? { status: search.status } : {}),
    page: search.page,
    page_size: search.page_size,
  }
}

export function validateAssessmentResultsSearchParams(raw: Record<string, unknown>): AssessmentResultsSearchParams {
  const schemeId =
    typeof raw.scheme_id === 'string' && UUID_REGEX.test(raw.scheme_id.trim()) ? raw.scheme_id.trim() : undefined
  const assessmentMonth =
    typeof raw.assessment_month === 'string' && YEAR_MONTH_REGEX.test(raw.assessment_month.trim())
      ? raw.assessment_month.trim()
      : undefined
  const batchId =
    typeof raw.batch_id === 'string' && UUID_REGEX.test(raw.batch_id.trim()) ? raw.batch_id.trim() : undefined
  const departmentId =
    typeof raw.department_id === 'string' && UUID_REGEX.test(raw.department_id.trim())
      ? raw.department_id.trim()
      : undefined
  const keyword = typeof raw.keyword === 'string' && raw.keyword.trim() ? raw.keyword.trim().slice(0, 64) : undefined
  const minScore = parseFiniteNumber(raw.min_score)
  const maxScore = parseFiniteNumber(raw.max_score)
  const sortBy =
    typeof raw.sort_by === 'string' && VALID_RESULT_SORT_BY.has(raw.sort_by)
      ? (raw.sort_by as ListAssessmentResultsSortBy)
      : undefined
  const sortOrder =
    typeof raw.sort_order === 'string' && VALID_RESULT_SORT_ORDER.has(raw.sort_order)
      ? (raw.sort_order as ListAssessmentResultsSortOrder)
      : undefined

  return {
    ...(schemeId ? { scheme_id: schemeId } : {}),
    ...(assessmentMonth ? { assessment_month: assessmentMonth } : {}),
    ...(batchId ? { batch_id: batchId } : {}),
    ...(departmentId ? { department_id: departmentId } : {}),
    ...(keyword ? { keyword } : {}),
    ...(minScore !== undefined ? { min_score: minScore } : {}),
    ...(maxScore !== undefined ? { max_score: maxScore } : {}),
    ...(sortBy ? { sort_by: sortBy } : {}),
    ...(sortOrder ? { sort_order: sortOrder } : {}),
    page: parsePositiveInt(raw.page, ASSESSMENT_DEFAULT_PAGE),
    page_size: parsePositiveInt(raw.page_size, ASSESSMENT_DEFAULT_PAGE_SIZE),
  }
}

export function toListAssessmentResultsApiParams(search: AssessmentResultsSearchParams): ListAssessmentResultsParams {
  return {
    ...(search.scheme_id ? { scheme_id: search.scheme_id } : {}),
    ...(search.assessment_month ? { assessment_month: search.assessment_month } : {}),
    ...(search.batch_id ? { batch_id: search.batch_id } : {}),
    ...(search.department_id ? { department_id: search.department_id } : {}),
    ...(search.keyword ? { keyword: search.keyword } : {}),
    ...(search.min_score !== undefined ? { min_score: search.min_score } : {}),
    ...(search.max_score !== undefined ? { max_score: search.max_score } : {}),
    ...(search.sort_by ? { sort_by: search.sort_by } : {}),
    ...(search.sort_order ? { sort_order: search.sort_order } : {}),
    page: search.page,
    page_size: search.page_size,
  }
}

export function toProTableResultSortValue(
  sortBy?: ListAssessmentResultsSortBy,
  sortOrder?: ListAssessmentResultsSortOrder,
): string | null {
  if (!sortBy) {
    return null
  }
  return sortOrder === ListAssessmentResultsSortOrder.desc ? `-${sortBy}` : sortBy
}

export function parseProTableResultSortValue(nextSort: string | null): {
  sort_by?: ListAssessmentResultsSortBy
  sort_order?: ListAssessmentResultsSortOrder
} {
  if (!nextSort) {
    return {}
  }
  const isDesc = nextSort.startsWith('-')
  const rawField = isDesc ? nextSort.slice(1) : nextSort
  if (!VALID_RESULT_SORT_BY.has(rawField)) {
    return {}
  }
  return {
    sort_by: rawField as ListAssessmentResultsSortBy,
    sort_order: isDesc ? ListAssessmentResultsSortOrder.desc : ListAssessmentResultsSortOrder.asc,
  }
}

export function validateAssessmentDashboardSearchParams(raw: Record<string, unknown>): AssessmentDashboardSearchParams {
  const schemeId =
    typeof raw.scheme_id === 'string' && UUID_REGEX.test(raw.scheme_id.trim()) ? raw.scheme_id.trim() : undefined
  const assessmentMonth =
    typeof raw.assessment_month === 'string' && YEAR_MONTH_REGEX.test(raw.assessment_month.trim())
      ? raw.assessment_month.trim()
      : undefined
  return {
    ...(schemeId ? { scheme_id: schemeId } : {}),
    ...(assessmentMonth ? { assessment_month: assessmentMonth } : {}),
  }
}

export function toGetAssessmentDashboardApiParams(
  search: AssessmentDashboardSearchParams,
): GetAssessmentDashboardParams {
  return {
    ...(search.scheme_id ? { scheme_id: search.scheme_id } : {}),
    ...(search.assessment_month ? { assessment_month: search.assessment_month } : {}),
  }
}
