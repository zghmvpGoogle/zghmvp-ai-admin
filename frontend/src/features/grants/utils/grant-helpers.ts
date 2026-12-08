import {
  DelegationDirection,
  DelegationFilterStatus,
  ErrorCode,
  TemporaryGrantSourceType,
  TemporaryGrantStatus,
} from '@/api/generated/model'
import { GRANTS_DEFAULT_PAGE, GRANTS_DEFAULT_PAGE_SIZE } from '@/features/grants/constants'
import { ApiError, isGloballyHandledClientError } from '@/lib/api-client'
import { formatNumber } from '@/lib/format'

export interface TemporaryGrantsSearchParams {
  tab: 'temporary' | 'delegations'
  temp_status?: TemporaryGrantStatus
  source_type?: TemporaryGrantSourceType
  delegation_status?: DelegationFilterStatus
  page: number
  page_size: number
}

export interface MyDelegationsSearchParams {
  direction: DelegationDirection
  status?: DelegationFilterStatus
  page: number
  page_size: number
}

export interface GrantsPagedSearchParams {
  page: number
  page_size: number
}

export interface PermissionHoldersSearchParams {
  permission_code?: string
  department_id?: string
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

const VALID_TEMP_STATUSES = new Set<string>(Object.values(TemporaryGrantStatus))
const VALID_SOURCE_TYPES = new Set<string>(Object.values(TemporaryGrantSourceType))
const VALID_DELEG_STATUSES = new Set<string>(Object.values(DelegationFilterStatus))

export function validateTemporaryGrantsSearchParams(raw: Record<string, unknown>): TemporaryGrantsSearchParams {
  const tab = raw.tab === 'delegations' ? 'delegations' : 'temporary'
  const tempStatus =
    typeof raw.temp_status === 'string' && VALID_TEMP_STATUSES.has(raw.temp_status)
      ? (raw.temp_status as TemporaryGrantStatus)
      : undefined
  const sourceType =
    typeof raw.source_type === 'string' && VALID_SOURCE_TYPES.has(raw.source_type)
      ? (raw.source_type as TemporaryGrantSourceType)
      : undefined
  const delegStatus =
    typeof raw.delegation_status === 'string' && VALID_DELEG_STATUSES.has(raw.delegation_status)
      ? (raw.delegation_status as DelegationFilterStatus)
      : undefined

  return {
    tab,
    ...(tempStatus ? { temp_status: tempStatus } : {}),
    ...(sourceType ? { source_type: sourceType } : {}),
    ...(delegStatus ? { delegation_status: delegStatus } : {}),
    page: toPositiveInt(raw.page, GRANTS_DEFAULT_PAGE, 10_000),
    page_size: toPositiveInt(raw.page_size, GRANTS_DEFAULT_PAGE_SIZE, 200),
  }
}

export function validateMyDelegationsSearchParams(raw: Record<string, unknown>): MyDelegationsSearchParams {
  const direction =
    raw.direction === DelegationDirection.incoming ? DelegationDirection.incoming : DelegationDirection.outgoing
  const status =
    typeof raw.status === 'string' && VALID_DELEG_STATUSES.has(raw.status)
      ? (raw.status as DelegationFilterStatus)
      : undefined
  return {
    direction,
    ...(status ? { status } : {}),
    page: toPositiveInt(raw.page, GRANTS_DEFAULT_PAGE, 10_000),
    page_size: toPositiveInt(raw.page_size, GRANTS_DEFAULT_PAGE_SIZE, 200),
  }
}

export function validateGrantsPagedSearchParams(raw: Record<string, unknown>): GrantsPagedSearchParams {
  return {
    page: toPositiveInt(raw.page, GRANTS_DEFAULT_PAGE, 10_000),
    page_size: toPositiveInt(raw.page_size, GRANTS_DEFAULT_PAGE_SIZE, 200),
  }
}

export function validatePermissionHoldersSearchParams(raw: Record<string, unknown>): PermissionHoldersSearchParams {
  const code = typeof raw.permission_code === 'string' ? raw.permission_code.trim() : ''
  const deptId = typeof raw.department_id === 'string' ? raw.department_id.trim() : ''
  return {
    ...(code ? { permission_code: code } : {}),
    ...(deptId ? { department_id: deptId } : {}),
    page: toPositiveInt(raw.page, GRANTS_DEFAULT_PAGE, 10_000),
    page_size: toPositiveInt(raw.page_size, GRANTS_DEFAULT_PAGE_SIZE, 200),
  }
}

export interface GrantErrorContext {
  permissionTitleByCode?: ReadonlyMap<string, string>
  departmentNameById?: ReadonlyMap<string, string>
  employeeNameById?: ReadonlyMap<string, string>
}

export interface GrantErrorResolution {
  message: string
  field?: string
  shouldRefresh?: boolean
}

export function resolveGrantError(error: unknown, context?: GrantErrorContext): GrantErrorResolution | null {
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
        const fieldKey = typeof error.detail?.field_key === 'string' ? error.detail.field_key : null
        const deptId = typeof error.detail?.department_id === 'string' ? error.detail.department_id : null
        const permLabel = permCode ? (context?.permissionTitleByCode?.get(permCode) ?? permCode) : null
        const deptLabel = deptId ? (context?.departmentNameById?.get(deptId) ?? deptId) : null
        const detailParts = [
          permLabel ? `权限「${permLabel}」` : null,
          fieldKey ? `敏感字段「${fieldKey}」` : null,
          deptLabel ? `部门「${deptLabel}」` : null,
        ].filter(Boolean)
        return {
          message:
            detailParts.length > 0
              ? `超出您本人的授权范围：${detailParts.join('、')}`
              : error.response.message || '超出您本人的授权范围',
          field: permCode ? 'permission_code' : fieldKey ? 'field_key' : deptId ? 'department_id' : undefined,
        }
      }
      case ErrorCode.SOD_CONFLICT: {
        const ruleId = typeof error.detail?.rule_id === 'string' ? error.detail.rule_id : null
        const rawCodes = Array.isArray(error.detail?.permission_codes)
          ? (error.detail.permission_codes as unknown[]).filter((c): c is string => typeof c === 'string')
          : []
        const formattedCodes = rawCodes.map((c) => context?.permissionTitleByCode?.get(c) ?? c)
        const rawEmpIds = Array.isArray(error.detail?.employee_ids)
          ? (error.detail.employee_ids as unknown[]).filter((e): e is string => typeof e === 'string')
          : []
        const total = typeof error.detail?.total === 'number' ? error.detail.total : rawEmpIds.length
        const formattedEmps = rawEmpIds.slice(0, 5).map((id) => context?.employeeNameById?.get(id) ?? id.slice(0, 8))

        const parts: string[] = ['违反职责分离规则']
        if (formattedCodes.length > 0) {
          parts.push(`互斥权限：${formattedCodes.join(' × ')}`)
        }
        if (ruleId) {
          parts.push(`规则编号：${ruleId.slice(0, 8)}`)
        }
        if (total > 0) {
          const empSummary =
            formattedEmps.length > 0
              ? `${formattedEmps.join('、')}${total > formattedEmps.length ? ` 等共 ${formatNumber(total)} 人` : ''}`
              : `共 ${formatNumber(total)} 名员工`
          parts.push(`冲突人员：${empSummary}`)
        }
        return {
          message: parts.join('；'),
          field: 'sod_conflict',
        }
      }
      case ErrorCode.OBJECT_VERSION_CONFLICT:
        return { message: '记录已被其他管理员修改，已为您刷新最新数据', shouldRefresh: true }
      case ErrorCode.NOT_FOUND:
        return { message: error.response.message || '目标对象不存在或不在您的可见范围内', shouldRefresh: true }
      default:
        return { message: error.response.message || '权限治理操作失败，请稍后重试' }
    }
  }
  return { message: '网络连接异常，请稍后重试' }
}
