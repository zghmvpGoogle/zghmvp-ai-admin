import { AssessmentSchemeStatus, type ListAssessmentSchemesParams } from '@/api/generated/model'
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

export interface AssessmentSchemeDetailSearchParams {
  tab?: AssessmentDetailTab
}

export interface AssessmentFormulaWorkbenchSearchParams {
  tab?: FormulaWorkbenchTab
}

const UUID_REGEX = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i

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
  if (raw.tab === FORMULA_WORKBENCH_TABS.confirm || raw.tab === FORMULA_WORKBENCH_TABS.diff) {
    return { tab: raw.tab }
  }
  return {}
}
