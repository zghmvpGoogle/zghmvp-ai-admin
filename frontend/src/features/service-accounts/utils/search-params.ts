import type { ListServiceAccountsParams, ServiceAccountStatus } from '@/api/generated/model'

export interface ServiceAccountsSearchParams {
  keyword?: string
  status?: ServiceAccountStatus
  department_id?: string
  page: number
  page_size: number
}

const DEFAULT_PAGE = 1
const DEFAULT_PAGE_SIZE = 20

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

export function validateServiceAccountsSearchParams(raw: Record<string, unknown>): ServiceAccountsSearchParams {
  const keyword = typeof raw.keyword === 'string' && raw.keyword.trim() ? raw.keyword.trim().slice(0, 64) : undefined
  const status: ServiceAccountStatus | undefined =
    raw.status === 'enabled' || raw.status === 'disabled' ? raw.status : undefined
  const departmentId =
    typeof raw.department_id === 'string' && raw.department_id.trim() ? raw.department_id.trim() : undefined

  return {
    ...(keyword ? { keyword } : {}),
    ...(status ? { status } : {}),
    ...(departmentId ? { department_id: departmentId } : {}),
    page: parsePositiveInt(raw.page, DEFAULT_PAGE),
    page_size: parsePositiveInt(raw.page_size, DEFAULT_PAGE_SIZE),
  }
}

export function toListServiceAccountsApiParams(search: ServiceAccountsSearchParams): ListServiceAccountsParams {
  return {
    ...(search.keyword ? { keyword: search.keyword } : {}),
    ...(search.status ? { status: search.status } : {}),
    ...(search.department_id ? { department_id: search.department_id } : {}),
    page: search.page,
    page_size: search.page_size,
  }
}
