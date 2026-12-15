import { DataSourceDbKind, DataSourceSslMode, DataSourceStatus } from '@/api/generated/model'
import type { ProChipColor, ProStatusTone } from '@/components/common/ProChip'
import type { ProSelectOption } from '@/components/common/ProSelect'

export const DATA_SOURCE_PERMISSIONS = {
  read: 'data_source:read',
  manage: 'data_source:manage',
} as const

export const DATA_SOURCE_DEFAULT_PAGE = 1
export const DATA_SOURCE_PAGE_SIZE_OPTIONS = [10, 20, 50, 100] as const

export const MIN_CONNECTOR_TIMEOUT_SECONDS = 1
export const MAX_CONNECTOR_TIMEOUT_SECONDS = 15
export const DEFAULT_CONNECTOR_TIMEOUT_SECONDS = 10

export const MIN_CONNECTOR_MAX_BYTES = 1024
export const MAX_CONNECTOR_MAX_BYTES = 20 * 1024 * 1024
export const DEFAULT_CONNECTOR_MAX_BYTES = 10 * 1024 * 1024

export type ConnectorAuthHeaderMode = 'none' | 'bearer' | 'basic'
export type RemoteFileFormat = 'csv' | 'parquet'

export interface DataSourceDbKindMeta {
  readonly badgeLabel: string
  readonly optionLabel: string
  readonly defaultPort: number
  readonly defaultAuthHeaderMode: ConnectorAuthHeaderMode
  readonly tone: ProChipColor
  readonly allowResourcePaths: boolean
}

export const DATA_SOURCE_DB_KIND_META: Readonly<Record<DataSourceDbKind, DataSourceDbKindMeta>> = {
  [DataSourceDbKind.postgresql]: {
    badgeLabel: 'PostgreSQL',
    optionLabel: 'PostgreSQL 只读库',
    defaultPort: 5432,
    defaultAuthHeaderMode: 'none',
    tone: 'accent',
    allowResourcePaths: false,
  },
  [DataSourceDbKind.http_json]: {
    badgeLabel: 'HTTPS JSON',
    optionLabel: '只读 HTTPS JSON API',
    defaultPort: 443,
    defaultAuthHeaderMode: 'none',
    tone: 'success',
    allowResourcePaths: true,
  },
  [DataSourceDbKind.clickhouse_http]: {
    badgeLabel: 'ClickHouse HTTP',
    optionLabel: 'ClickHouse 只读 HTTP',
    defaultPort: 8443,
    defaultAuthHeaderMode: 'basic',
    tone: 'warning',
    allowResourcePaths: false,
  },
  [DataSourceDbKind.remote_file_https]: {
    badgeLabel: '远程 HTTPS 文件',
    optionLabel: '远程 HTTPS CSV/Parquet 文件',
    defaultPort: 443,
    defaultAuthHeaderMode: 'none',
    tone: 'default',
    allowResourcePaths: true,
  },
}

export const DATA_SOURCE_DB_KIND_OPTIONS: readonly ProSelectOption[] = [
  { value: DataSourceDbKind.postgresql, label: 'PostgreSQL 只读库' },
  { value: DataSourceDbKind.http_json, label: '只读 HTTPS JSON API' },
  { value: DataSourceDbKind.clickhouse_http, label: 'ClickHouse 只读 HTTP' },
  { value: DataSourceDbKind.remote_file_https, label: '远程 HTTPS CSV/Parquet 文件' },
]

export const CONNECTOR_AUTH_HEADER_MODE_OPTIONS: readonly ProSelectOption[] = [
  { value: 'none', label: '无认证头（none）' },
  { value: 'bearer', label: 'Bearer 令牌（使用下方加密凭据）' },
  { value: 'basic', label: 'HTTP Basic（使用下方账号与加密凭据）' },
]

export const CONNECTOR_REMOTE_FILE_FORMAT_OPTIONS: readonly ProSelectOption[] = [
  { value: 'csv', label: 'CSV 表格文件（csv）' },
  { value: 'parquet', label: 'Parquet 列存文件（parquet）' },
]

export const DATA_SOURCE_STATUS_META: Record<DataSourceStatus, { label: string; tone: ProStatusTone }> = {
  [DataSourceStatus.enabled]: { label: '已启用', tone: 'success' },
  [DataSourceStatus.disabled]: { label: '已停用', tone: 'muted' },
}

export const DATA_SOURCE_SSL_MODE_LABELS: Record<DataSourceSslMode, string> = {
  [DataSourceSslMode.disable]: '关闭（disable）',
  [DataSourceSslMode.prefer]: '优先（prefer）',
  [DataSourceSslMode.require]: '强制（require）',
}

export const DATA_SOURCE_SSL_MODE_OPTIONS: readonly ProSelectOption[] = [
  { value: DataSourceSslMode.prefer, label: '优先加密（prefer）' },
  { value: DataSourceSslMode.require, label: '强制加密（require）' },
  { value: DataSourceSslMode.disable, label: '不启用 SSL（disable）' },
]

export const DATA_SOURCE_STATUS_FILTER_OPTIONS: readonly ProSelectOption[] = [
  { value: '', label: '全部状态' },
  { value: DataSourceStatus.enabled, label: '已启用' },
  { value: DataSourceStatus.disabled, label: '已停用' },
]
