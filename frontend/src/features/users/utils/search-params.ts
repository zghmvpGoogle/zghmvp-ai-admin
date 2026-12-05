import { EmployeeSortField, TenantMembershipStatus, type ListEmployeesParams } from '@/api/generated/model'
import { USERS_DEFAULT_PAGE, USERS_DEFAULT_PAGE_SIZE } from '@/features/users/constants'

export interface UsersSearchParams {
  page: number
  page_size: number
  sort?: EmployeeSortField
  keyword?: string
  department_id?: string
  include_descendants?: boolean
  member_status?: TenantMembershipStatus
  role_id?: string
}

const VALID_SORT_FIELDS = new Set<string>(Object.values(EmployeeSortField))
const VALID_MEMBER_STATUS = new Set<string>(Object.values(TenantMembershipStatus))

function parsePositiveInt(value: unknown, fallback: number): number {
  const num = typeof value === 'number' ? value : typeof value === 'string' ? Number.parseInt(value, 10) : Number.NaN
  return Number.isSafeInteger(num) && num >= 1 ? num : fallback
}

function parseOptionalString(value: unknown): string | undefined {
  if (typeof value !== 'string') {
    return undefined
  }
  const trimmed = value.trim()
  return trimmed.length > 0 ? trimmed : undefined
}

function parseOptionalBoolean(value: unknown): boolean | undefined {
  if (typeof value === 'boolean') {
    return value
  }
  if (value === 'true') {
    return true
  }
  if (value === 'false') {
    return false
  }
  return undefined
}

export function validateUsersSearchParams(search: Record<string, unknown>): UsersSearchParams {
  const page = parsePositiveInt(search.page, USERS_DEFAULT_PAGE)
  const pageSize = parsePositiveInt(search.page_size, USERS_DEFAULT_PAGE_SIZE)
  const rawSort = parseOptionalString(search.sort)
  const sort = rawSort && VALID_SORT_FIELDS.has(rawSort) ? (rawSort as EmployeeSortField) : undefined
  const keyword = parseOptionalString(search.keyword)
  const departmentId = parseOptionalString(search.department_id)
  const includeDescendants = parseOptionalBoolean(search.include_descendants)
  const rawStatus = parseOptionalString(search.member_status)
  const memberStatus =
    rawStatus && VALID_MEMBER_STATUS.has(rawStatus) ? (rawStatus as TenantMembershipStatus) : undefined
  const roleId = parseOptionalString(search.role_id)

  return {
    page,
    page_size: pageSize,
    ...(sort ? { sort } : {}),
    ...(keyword ? { keyword } : {}),
    ...(departmentId ? { department_id: departmentId } : {}),
    ...(includeDescendants !== undefined ? { include_descendants: includeDescendants } : {}),
    ...(memberStatus ? { member_status: memberStatus } : {}),
    ...(roleId ? { role_id: roleId } : {}),
  }
}

export function toListEmployeesApiParams(search: UsersSearchParams): ListEmployeesParams {
  return {
    page: search.page,
    page_size: search.page_size,
    ...(search.sort ? { sort: search.sort } : {}),
    ...(search.keyword ? { keyword: search.keyword } : {}),
    ...(search.department_id
      ? {
          department_id: search.department_id,
          include_descendants: search.include_descendants ?? true,
        }
      : search.include_descendants !== undefined
        ? { include_descendants: search.include_descendants }
        : {}),
    ...(search.member_status ? { member_status: search.member_status } : {}),
    ...(search.role_id ? { role_id: search.role_id } : {}),
  }
}
