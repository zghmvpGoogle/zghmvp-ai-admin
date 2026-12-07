import { FileCategory, FileListSort, FileStatus, type ListTenantFilesParams } from '@/api/generated/model'
import {
  DEFAULT_FILES_SORT,
  FILES_DEFAULT_PAGE,
  FILES_DEFAULT_PAGE_SIZE,
  FILES_MAX_PAGE_SIZE,
} from '@/features/files/constants'

export interface FilesSearchParams {
  category?: FileCategory
  status?: FileStatus
  keyword?: string
  created_from?: string
  created_to?: string
  sort?: FileListSort
  page: number
  page_size: number
}

const VALID_CATEGORIES = new Set<string>(Object.values(FileCategory))
const VALID_STATUSES = new Set<string>(Object.values(FileStatus))
const VALID_SORTS = new Set<string>(Object.values(FileListSort))
const DATE_RE = /^\d{4}-\d{2}-\d{2}$/

function parsePositiveInt(raw: unknown, fallback: number, max?: number): number {
  const num =
    typeof raw === 'number'
      ? raw
      : typeof raw === 'string' && raw.trim() !== ''
        ? Number.parseInt(raw.trim(), 10)
        : Number.NaN
  if (!Number.isSafeInteger(num) || num < 1) {
    return fallback
  }
  return max !== undefined ? Math.min(num, max) : num
}

export function validateFilesSearchParams(raw: Record<string, unknown>): FilesSearchParams {
  const page = parsePositiveInt(raw.page, FILES_DEFAULT_PAGE)
  const page_size = parsePositiveInt(raw.page_size, FILES_DEFAULT_PAGE_SIZE, FILES_MAX_PAGE_SIZE)
  const result: FilesSearchParams = { page, page_size }

  if (typeof raw.category === 'string' && VALID_CATEGORIES.has(raw.category)) {
    result.category = raw.category as FileCategory
  }
  if (typeof raw.status === 'string' && VALID_STATUSES.has(raw.status)) {
    result.status = raw.status as FileStatus
  }
  if (typeof raw.keyword === 'string' && raw.keyword.trim().length > 0) {
    result.keyword = raw.keyword.trim()
  }
  if (typeof raw.created_from === 'string' && DATE_RE.test(raw.created_from.trim())) {
    result.created_from = raw.created_from.trim()
  }
  if (typeof raw.created_to === 'string' && DATE_RE.test(raw.created_to.trim())) {
    result.created_to = raw.created_to.trim()
  }
  if (typeof raw.sort === 'string' && VALID_SORTS.has(raw.sort)) {
    result.sort = raw.sort as FileListSort
  }
  return result
}

export function toListTenantFilesApiParams(search: FilesSearchParams): ListTenantFilesParams {
  return {
    page: search.page,
    page_size: search.page_size,
    sort: search.sort ?? DEFAULT_FILES_SORT,
    ...(search.category ? { category: search.category } : {}),
    ...(search.status ? { status: search.status } : {}),
    ...(search.keyword ? { keyword: search.keyword } : {}),
    ...(search.created_from ? { created_from: `${search.created_from}T00:00:00+08:00` } : {}),
    ...(search.created_to ? { created_to: `${search.created_to}T23:59:59.999999+08:00` } : {}),
  }
}

export function fileSortToProTableSort(sort: FileListSort | undefined): string {
  switch (sort ?? DEFAULT_FILES_SORT) {
    case FileListSort.created_at_asc:
      return 'created_at'
    case FileListSort.created_at_desc:
      return '-created_at'
    case FileListSort.size_asc:
      return 'size_bytes'
    case FileListSort.size_desc:
      return '-size_bytes'
  }
}

export function proTableSortToFileSort(nextSort: string | null): FileListSort | undefined {
  switch (nextSort) {
    case 'created_at':
      return FileListSort.created_at_asc
    case '-created_at':
      return FileListSort.created_at_desc
    case 'size_bytes':
      return FileListSort.size_asc
    case '-size_bytes':
      return FileListSort.size_desc
    default:
      return undefined
  }
}
