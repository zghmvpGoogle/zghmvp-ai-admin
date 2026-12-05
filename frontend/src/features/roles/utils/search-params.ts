import { ROLES_DEFAULT_PAGE, ROLES_DEFAULT_PAGE_SIZE } from '@/features/roles/constants'

export interface RolesSearchParams {
  page: number
  page_size: number
}

function parsePositiveInt(value: unknown, fallback: number): number {
  const num = typeof value === 'number' ? value : typeof value === 'string' ? Number.parseInt(value, 10) : Number.NaN
  return Number.isSafeInteger(num) && num >= 1 ? num : fallback
}

export function validateRolesSearchParams(search: Record<string, unknown>): RolesSearchParams {
  return {
    page: parsePositiveInt(search.page, ROLES_DEFAULT_PAGE),
    page_size: parsePositiveInt(search.page_size, ROLES_DEFAULT_PAGE_SIZE),
  }
}
