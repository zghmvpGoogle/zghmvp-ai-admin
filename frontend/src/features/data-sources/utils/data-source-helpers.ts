import { ErrorCode } from '@/api/generated/model'
import { parseValidationDetail } from '@/components/common/form-validation'
import { ApiError } from '@/lib/api-client'

const SQL_IDENTIFIER_REGEX = /^[A-Za-z_][A-Za-z0-9_]{0,62}$/
const MAX_ALLOWED_TABLES = 200

export function parseAllowedTablesInput(raw: string): { tables: string[]; invalidNames: string[] } {
  if (!raw.trim()) {
    return { tables: [], invalidNames: [] }
  }
  const tokens = raw
    .split(/[\n,，;；]+/)
    .map((item) => item.trim())
    .filter((item) => item.length > 0)

  const seen = new Set<string>()
  const tables: string[] = []
  const invalidNames: string[] = []

  for (const token of tokens) {
    if (!SQL_IDENTIFIER_REGEX.test(token)) {
      if (!invalidNames.includes(token)) {
        invalidNames.push(token)
      }
      continue
    }
    if (!seen.has(token)) {
      seen.add(token)
      tables.push(token)
    }
  }
  return { tables, invalidNames }
}

export function validateAllowedTablesCount(tables: readonly string[]): string | undefined {
  if (tables.length > MAX_ALLOWED_TABLES) {
    return `单个数据源最多配置 ${String(MAX_ALLOWED_TABLES)} 张白名单表`
  }
  return undefined
}

export function extractDataSourceValidationFieldErrors(
  error: unknown,
  allowedFields: readonly string[],
): Record<string, string> {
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

export function resolveDataSourceActionError(error: unknown): { message: string; shouldRefresh?: boolean } | null {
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
      return { message: '操作被拒绝：禁止连接系统内部平台库、租户库或链路本地/云元数据地址，或当前账号无权限' }
    case ErrorCode.PLAN_LIMIT_EXCEEDED:
      return { message: '当前租户功能套餐未开通业务数据源管理功能' }
    case ErrorCode.OBJECT_VERSION_CONFLICT:
      return { message: '数据源配置已被他人修改，页面已自动刷新最新数据', shouldRefresh: true }
    case ErrorCode.NOT_FOUND:
      return { message: '目标业务数据源不存在，请刷新列表', shouldRefresh: true }
    case ErrorCode.VALIDATION_FAILED:
      return { message: '输入参数或目标连接校验失败，请检查配置项后重试' }
    default:
      return { message: '操作未能完成，请稍后重试' }
  }
}
