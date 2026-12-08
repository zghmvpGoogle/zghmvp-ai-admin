import type { DataSourceStatus, ListDataSourcesParams } from '@/api/generated/model'

export interface DataSourcesSearchParams {
  keyword?: string
  status?: DataSourceStatus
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

export function validateDataSourcesSearchParams(raw: Record<string, unknown>): DataSourcesSearchParams {
  const keyword = typeof raw.keyword === 'string' && raw.keyword.trim() ? raw.keyword.trim().slice(0, 64) : undefined
  const status: DataSourceStatus | undefined =
    raw.status === 'enabled' || raw.status === 'disabled' ? raw.status : undefined

  return {
    ...(keyword ? { keyword } : {}),
    ...(status ? { status } : {}),
    page: parsePositiveInt(raw.page, DEFAULT_PAGE),
    page_size: parsePositiveInt(raw.page_size, DEFAULT_PAGE_SIZE),
  }
}

export function toListDataSourcesApiParams(search: DataSourcesSearchParams): ListDataSourcesParams {
  return {
    ...(search.keyword ? { keyword: search.keyword } : {}),
    ...(search.status ? { status: search.status } : {}),
    page: search.page,
    page_size: search.page_size,
  }
}
