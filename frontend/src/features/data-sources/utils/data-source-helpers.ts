import { DataSourceDbKind, ErrorCode, type DataSourceItem } from '@/api/generated/model'
import { parseValidationDetail } from '@/components/common/form-validation'
import {
  DATA_SOURCE_DB_KIND_META,
  DEFAULT_CONNECTOR_MAX_BYTES,
  DEFAULT_CONNECTOR_TIMEOUT_SECONDS,
  type ConnectorAuthHeaderMode,
  type RemoteFileFormat,
} from '@/features/data-sources/constants'
import { ApiError } from '@/lib/api-client'

const SQL_IDENTIFIER_REGEX = /^[A-Za-z_][A-Za-z0-9_]{0,62}$/
const RECORDS_PATH_REGEX = /^[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)*$/
const MAX_ALLOWED_TABLES = 200

function hasWhitespaceOrControlChar(value: string): boolean {
  for (let i = 0; i < value.length; i += 1) {
    const code = value.charCodeAt(i)
    if (code <= 0x1f || code === 0x7f || /\s/.test(value[i] ?? '')) {
      return true
    }
  }
  return false
}

export function normalizeEndpointPath(raw: string): { normalized: string; error?: string } {
  const cleaned = raw.trim()
  if (!cleaned) {
    return { normalized: '/' }
  }
  if (cleaned.length > 255) {
    return { normalized: cleaned, error: '接口/目录路径长度不能超过 255 个字符' }
  }
  if (hasWhitespaceOrControlChar(cleaned)) {
    return { normalized: cleaned, error: '接口/目录路径不能包含空白或控制字符' }
  }
  if (!cleaned.startsWith('/')) {
    return { normalized: cleaned, error: '接口/目录路径必须以 / 开头（例如 /v1）' }
  }
  if (
    cleaned.includes('://') ||
    cleaned.includes('\\') ||
    cleaned.includes('?') ||
    cleaned.includes('#') ||
    cleaned.includes('@')
  ) {
    return { normalized: cleaned, error: '接口/目录路径包含不允许的字符或协议前缀' }
  }
  if (cleaned.startsWith('//')) {
    return { normalized: cleaned, error: '接口/目录路径不得以 // 开头' }
  }
  const segments = cleaned.split('/').filter(Boolean)
  if (segments.some((seg) => seg === '.' || seg === '..')) {
    return { normalized: cleaned, error: '接口/目录路径禁止包含相对目录跳转（. 或 ..）' }
  }
  return { normalized: segments.length > 0 ? `/${segments.join('/')}` : '/' }
}

export function validateRecordsPath(raw: string): string | undefined {
  const cleaned = raw.trim()
  if (!cleaned) {
    return undefined
  }
  if (cleaned.length > 128) {
    return '记录数组路径长度不能超过 128 个字符'
  }
  if (!RECORDS_PATH_REGEX.test(cleaned)) {
    return '仅支持字母、数字、下划线与点分路径（例如 data.items）'
  }
  return undefined
}

function normalizeResourcePathToken(raw: string): string | null {
  const cleaned = raw.trim()
  if (!cleaned || cleaned.length > 128) {
    return null
  }
  if (hasWhitespaceOrControlChar(cleaned)) {
    return null
  }
  if (
    cleaned.includes('://') ||
    cleaned.includes('\\') ||
    cleaned.includes('?') ||
    cleaned.includes('#') ||
    cleaned.includes('@') ||
    cleaned.startsWith('//')
  ) {
    return null
  }
  const trimmed = cleaned.replace(/^\/+/, '')
  const segments = trimmed.split('/').filter(Boolean)
  if (segments.length === 0 || segments.some((seg) => seg === '.' || seg === '..')) {
    return null
  }
  return segments.join('/')
}

export function parseAllowedTablesInput(
  raw: string,
  options?: { allowResourcePaths?: boolean },
): { tables: string[]; invalidNames: string[] } {
  if (!raw.trim()) {
    return { tables: [], invalidNames: [] }
  }
  const allowResourcePaths = options?.allowResourcePaths === true
  const tokens = raw
    .split(/[\n,，;；]+/)
    .map((item) => item.trim())
    .filter((item) => item.length > 0)

  const seen = new Set<string>()
  const tables: string[] = []
  const invalidNames: string[] = []

  for (const token of tokens) {
    if (allowResourcePaths) {
      const normalized = normalizeResourcePathToken(token)
      if (normalized === null) {
        if (!invalidNames.includes(token)) {
          invalidNames.push(token)
        }
        continue
      }
      if (!seen.has(normalized)) {
        seen.add(normalized)
        tables.push(normalized)
      }
      continue
    }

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
    return `单个数据源最多配置 ${String(MAX_ALLOWED_TABLES)} 张白名单表或资源路径`
  }
  return undefined
}

export interface ParsedConnectorConfigState {
  readonly endpointPath: string
  readonly recordsPath: string
  readonly fileFormat: RemoteFileFormat
  readonly authHeaderMode: ConnectorAuthHeaderMode
  readonly queryTimeoutSeconds: number
  readonly maxBytes: number
}

export function readConnectorConfigFromItem(
  item: Pick<DataSourceItem, 'db_kind' | 'connector_config'> | null | undefined,
): ParsedConnectorConfigState {
  const kind = item?.db_kind ?? DataSourceDbKind.postgresql
  const defaultAuth = DATA_SOURCE_DB_KIND_META[kind].defaultAuthHeaderMode
  const cfg = item?.connector_config ?? {}

  const rawEndpoint = cfg.endpoint_path
  const endpointPath = typeof rawEndpoint === 'string' && rawEndpoint.trim() ? rawEndpoint.trim() : '/'

  const rawRecords = cfg.records_path
  const recordsPath = typeof rawRecords === 'string' ? rawRecords.trim() : ''

  const rawFormat = cfg.file_format
  const fileFormat: RemoteFileFormat = rawFormat === 'parquet' ? 'parquet' : 'csv'

  const rawAuth = cfg.auth_header_mode
  const authHeaderMode: ConnectorAuthHeaderMode =
    rawAuth === 'none' || rawAuth === 'bearer' || rawAuth === 'basic' ? rawAuth : defaultAuth

  const rawTimeout = cfg.query_timeout_seconds
  const queryTimeoutSeconds =
    typeof rawTimeout === 'number' && Number.isInteger(rawTimeout) ? rawTimeout : DEFAULT_CONNECTOR_TIMEOUT_SECONDS

  const rawMaxBytes = cfg.max_bytes
  const maxBytes =
    typeof rawMaxBytes === 'number' && Number.isInteger(rawMaxBytes) ? rawMaxBytes : DEFAULT_CONNECTOR_MAX_BYTES

  return {
    endpointPath,
    recordsPath,
    fileFormat,
    authHeaderMode,
    queryTimeoutSeconds,
    maxBytes,
  }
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
