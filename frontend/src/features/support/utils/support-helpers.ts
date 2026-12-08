import { ErrorCode, SupportAccessFilterStatus, type RolePermissionCatalogGroup } from '@/api/generated/model'
import {
  NON_DELEGATABLE_AUTH_PREFIXES,
  SUPPORT_DEFAULT_PAGE,
  SUPPORT_DEFAULT_PAGE_SIZE,
} from '@/features/support/constants'
import { ApiError, isGloballyHandledClientError } from '@/lib/api-client'

export interface SupportAccessSearchParams {
  status?: SupportAccessFilterStatus
  page: number
  page_size: number
}

const VALID_FILTER_STATUSES = new Set<string>(Object.values(SupportAccessFilterStatus))

function toPositiveInt(raw: unknown, fallback: number, max = 200): number {
  const num = typeof raw === 'number' ? raw : typeof raw === 'string' ? Number.parseInt(raw, 10) : Number.NaN
  if (!Number.isFinite(num) || num < 1) {
    return fallback
  }
  return Math.min(Math.floor(num), max)
}

export function validateSupportAccessSearchParams(raw: Record<string, unknown>): SupportAccessSearchParams {
  const rawStatus =
    typeof raw.status === 'string' && VALID_FILTER_STATUSES.has(raw.status)
      ? (raw.status as SupportAccessFilterStatus)
      : undefined
  return {
    ...(rawStatus ? { status: rawStatus } : {}),
    page: toPositiveInt(raw.page, SUPPORT_DEFAULT_PAGE, 10_000),
    page_size: toPositiveInt(raw.page_size, SUPPORT_DEFAULT_PAGE_SIZE, 200),
  }
}

export function isSupportReadablePermissionCode(code: string): boolean {
  if (!code.endsWith(':read')) {
    return false
  }
  return !NON_DELEGATABLE_AUTH_PREFIXES.some((prefix) => code.startsWith(prefix))
}

export function filterSupportReadablePermissionGroups(
  groups: readonly RolePermissionCatalogGroup[],
): RolePermissionCatalogGroup[] {
  const result: RolePermissionCatalogGroup[] = []
  for (const group of groups) {
    const allowed = group.permissions.filter((perm) => isSupportReadablePermissionCode(perm.code))
    if (allowed.length > 0) {
      result.push({
        ...group,
        permissions: allowed,
      })
    }
  }
  return result
}

export interface SupportErrorContext {
  permissionTitleByCode?: ReadonlyMap<string, string>
  departmentNameById?: ReadonlyMap<string, string>
}

export function resolveSupportActionError(
  error: unknown,
  context?: SupportErrorContext,
): {
  message: string
  field?: 'permission_codes' | 'department_ids' | 'expires_at' | 'reason' | 'platform_admin_account_id'
} | null {
  if (isGloballyHandledClientError(error)) {
    return null
  }
  if (error instanceof ApiError) {
    switch (error.code) {
      case ErrorCode.AUTH_REQUIRED:
      case ErrorCode.AUTH_SESSION_REVOKED:
      case ErrorCode.AUTH_SESSION_STALE:
      case ErrorCode.PASSWORD_CHANGE_REQUIRED:
      case ErrorCode.TENANT_SELECTION_REQUIRED:
      case ErrorCode.TENANT_UNAVAILABLE:
      case ErrorCode.TENANT_MAINTENANCE:
        return null
      case ErrorCode.GRANT_EXCEEDS_OPERATOR: {
        const permCode = typeof error.detail?.permission_code === 'string' ? error.detail.permission_code : null
        const deptId = typeof error.detail?.department_id === 'string' ? error.detail.department_id : null
        const permLabel = permCode ? (context?.permissionTitleByCode?.get(permCode) ?? permCode) : null
        const deptLabel = deptId ? (context?.departmentNameById?.get(deptId) ?? deptId) : null
        const parts: string[] = ['超出您本人的授权范围']
        if (permLabel) {
          parts.push(`权限「${permLabel}」`)
        }
        if (deptLabel) {
          parts.push(`部门「${deptLabel}」`)
        }
        return {
          message: parts.join('：'),
          field: permCode ? 'permission_codes' : deptId ? 'department_ids' : undefined,
        }
      }
      case ErrorCode.NOT_FOUND:
        return { message: error.response.message || '排障授权记录或目标管理员不存在' }
      default:
        return { message: error.response.message || '排障授权操作失败，请稍后重试' }
    }
  }
  return { message: '网络连接异常，请稍后重试' }
}
