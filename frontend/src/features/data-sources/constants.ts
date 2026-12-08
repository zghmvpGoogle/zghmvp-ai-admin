import { DataSourceSslMode, DataSourceStatus } from '@/api/generated/model'
import type { ProStatusTone } from '@/components/common/ProChip'
import type { ProSelectOption } from '@/components/common/ProSelect'

export const DATA_SOURCE_PERMISSIONS = {
  read: 'assessment:data_source:read',
  manage: 'assessment:data_source:manage',
} as const

export const DATA_SOURCE_DEFAULT_PAGE = 1
export const DATA_SOURCE_PAGE_SIZE_OPTIONS = [10, 20, 50, 100] as const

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
