import {
  ErrorCode,
  ServiceAccountStatus,
  type FilterDepartmentNode,
  type ListServiceAccountsParams,
} from '@/api/generated/model'
import { parseValidationDetail } from '@/components/common/form-validation'
import { SERVICE_ACCOUNT_DEFAULT_PAGE, SERVICE_ACCOUNT_DEFAULT_PAGE_SIZE } from '@/features/service-accounts/constants'
import { ApiError } from '@/lib/api-client'

export interface ServiceAccountsSearchParams {
  keyword?: string
  status?: ServiceAccountStatus
  department_id?: string
  page: number
  page_size: number
}

export interface FlatServiceDepartmentOption {
  department_id: string
  name: string
  label: string
  selectable: boolean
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

export function validateServiceAccountsSearchParams(raw: Record<string, unknown>): ServiceAccountsSearchParams {
  const keyword = typeof raw.keyword === 'string' && raw.keyword.trim() ? raw.keyword.trim().slice(0, 64) : undefined
  const status =
    raw.status === ServiceAccountStatus.enabled || raw.status === ServiceAccountStatus.disabled ? raw.status : undefined
  const departmentId =
    typeof raw.department_id === 'string' && raw.department_id.trim() ? raw.department_id.trim() : undefined

  return {
    ...(keyword ? { keyword } : {}),
    ...(status ? { status } : {}),
    ...(departmentId ? { department_id: departmentId } : {}),
    page: parsePositiveInt(raw.page, SERVICE_ACCOUNT_DEFAULT_PAGE),
    page_size: parsePositiveInt(raw.page_size, SERVICE_ACCOUNT_DEFAULT_PAGE_SIZE),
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

export function flattenServiceAccountDepartments(
  nodes: readonly FilterDepartmentNode[],
): FlatServiceDepartmentOption[] {
  const result: FlatServiceDepartmentOption[] = []
  const walk = (items: readonly FilterDepartmentNode[], depth: number) => {
    const prefix = depth > 0 ? `${'　'.repeat(depth)}└ ` : ''
    for (const node of items) {
      result.push({
        department_id: node.department_id,
        name: node.name,
        label: `${prefix}${node.name}`,
        selectable: node.selectable,
      })
      const children = node.children ?? []
      if (children.length > 0) {
        walk(children, depth + 1)
      }
    }
  }
  walk(nodes, 0)
  return result
}

export function parseAllowedCidrsInput(raw: string): string[] {
  if (!raw.trim()) {
    return []
  }
  return raw
    .split(/[\n,，;；]+/)
    .map((item) => item.trim())
    .filter((item) => item.length > 0)
}

export function extractValidationFieldErrors(error: unknown, allowedFields: readonly string[]): Record<string, string> {
  const parsed = parseValidationDetail(error)
  if (!parsed.isValidationError || parsed.items.length === 0) {
    return {}
  }
  const allowed = new Set(allowedFields)
  const result: Record<string, string> = {}
  for (const item of parsed.items) {
    const matched = item.candidates.find((candidate) => allowed.has(candidate))
    if (matched) {
      result[matched] = result[matched] ? `${result[matched]}；${item.message}` : item.message
    }
  }
  return result
}

export function resolveServiceAccountActionError(error: unknown): { message: string; shouldRefresh?: boolean } | null {
  if (!(error instanceof ApiError)) {
    return { message: '操作失败，请检查网络后重试' }
  }
  switch (error.code) {
    case ErrorCode.AUTH_REQUIRED:
    case ErrorCode.AUTH_TOKEN_EXPIRED:
    case ErrorCode.AUTH_SESSION_REVOKED:
    case ErrorCode.AUTH_SESSION_STALE:
    case ErrorCode.TENANT_UNAVAILABLE:
    case ErrorCode.TENANT_MAINTENANCE:
    case ErrorCode.SYSTEM_MAINTENANCE:
      return null
    case ErrorCode.PERMISSION_DENIED:
      return { message: '权限不足或所选角色包含禁止授予服务账号的高危权限' }
    case ErrorCode.GRANT_EXCEEDS_OPERATOR:
      return { message: '所选角色或生效部门超出您本人的授权范围' }
    case ErrorCode.SOD_CONFLICT:
      return { message: '所选角色组合触发职责分离冲突，请调整后重试' }
    case ErrorCode.PLAN_LIMIT_EXCEEDED:
      return { message: '当前租户功能套餐未开通服务账号管理功能' }
    case ErrorCode.OBJECT_VERSION_CONFLICT:
      return { message: '服务账号已被他人修改，页面已自动刷新最新数据', shouldRefresh: true }
    case ErrorCode.SERVICE_ACCOUNT_STATE_CONFLICT:
      return { message: '服务账号或密钥当前状态不支持该操作（可能已达 10 把密钥上限或已变更）', shouldRefresh: true }
    case ErrorCode.NOT_FOUND:
      return { message: '目标服务账号或 API 密钥不存在，请刷新列表', shouldRefresh: true }
    case ErrorCode.VALIDATION_FAILED:
      return { message: '输入参数有误，请检查表单红色提示后重试' }
    default:
      return { message: '操作未能完成，请稍后重试' }
  }
}
