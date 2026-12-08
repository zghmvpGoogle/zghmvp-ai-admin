import { ErrorCode } from '@/api/generated/model'
import { GROUPS_DEFAULT_PAGE, GROUPS_DEFAULT_PAGE_SIZE } from '@/features/groups/constants'
import { ApiError, isGloballyHandledClientError } from '@/lib/api-client'
import { formatNumber } from '@/lib/format'

export interface GroupsSearchParams {
  keyword?: string
  page: number
  page_size: number
}

function toPositiveInt(raw: unknown, fallback: number, max = 200): number {
  const num = typeof raw === 'number' ? raw : typeof raw === 'string' ? Number.parseInt(raw, 10) : Number.NaN
  if (!Number.isFinite(num) || num < 1) {
    return fallback
  }
  return Math.min(Math.floor(num), max)
}

export function validateGroupsSearchParams(raw: Record<string, unknown>): GroupsSearchParams {
  const kw = typeof raw.keyword === 'string' ? raw.keyword.trim() : ''
  return {
    ...(kw.length > 0 ? { keyword: kw } : {}),
    page: toPositiveInt(raw.page, GROUPS_DEFAULT_PAGE, 10_000),
    page_size: toPositiveInt(raw.page_size, GROUPS_DEFAULT_PAGE_SIZE, 200),
  }
}

export interface GroupErrorResolution {
  message: string
  shouldRefresh?: boolean
}

export function resolveGroupError(
  error: unknown,
  context?: { departmentNameById?: ReadonlyMap<string, string> },
): GroupErrorResolution | null {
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
      case ErrorCode.OBJECT_VERSION_CONFLICT:
        return { message: '用户组已被其他管理员修改，已为您刷新最新信息', shouldRefresh: true }
      case ErrorCode.NOT_FOUND:
        return { message: error.response.message || '用户组、成员或角色不存在', shouldRefresh: true }
      case ErrorCode.OBJECT_IN_USE: {
        const rawRefs: unknown = error.detail?.references
        const refCount =
          typeof error.detail?.template_count === 'number'
            ? error.detail.template_count
            : typeof rawRefs === 'object' &&
                rawRefs !== null &&
                typeof (rawRefs as Record<string, unknown>).permission_templates === 'number'
              ? ((rawRefs as Record<string, unknown>).permission_templates as number)
              : null
        return {
          message:
            refCount !== null
              ? `该用户组仍被 ${formatNumber(refCount)} 个权限模板引用，请先从模板中移除后再删除`
              : error.response.message || '该用户组仍被权限模板引用，无法删除',
        }
      }
      case ErrorCode.GRANT_EXCEEDS_OPERATOR: {
        const permCode = typeof error.detail?.permission_code === 'string' ? error.detail.permission_code : null
        const deptId = typeof error.detail?.department_id === 'string' ? error.detail.department_id : null
        const deptName = deptId ? (context?.departmentNameById?.get(deptId) ?? deptId) : null
        const details = [permCode ? `权限「${permCode}」` : null, deptName ? `部门「${deptName}」` : null].filter(
          Boolean,
        )
        return {
          message: details.length > 0 ? `超出您本人的授权范围（${details.join('，')}）` : '超出您本人的授权范围',
        }
      }
      case ErrorCode.SOD_CONFLICT: {
        const codes = Array.isArray(error.detail?.permission_codes)
          ? (error.detail.permission_codes as unknown[]).filter((c): c is string => typeof c === 'string')
          : []
        const empIds = Array.isArray(error.detail?.employee_ids) ? error.detail.employee_ids.length : 0
        const parts = ['违反职责分离规则']
        if (codes.length > 0) {
          parts.push(`互斥权限：${codes.join(' × ')}`)
        }
        if (empIds > 0) {
          parts.push(`影响 ${formatNumber(empIds)} 名员工`)
        }
        return { message: parts.join('；') }
      }
      default:
        return { message: error.response.message || '用户组操作失败，请稍后重试' }
    }
  }
  return { message: '网络连接异常，请稍后重试' }
}
