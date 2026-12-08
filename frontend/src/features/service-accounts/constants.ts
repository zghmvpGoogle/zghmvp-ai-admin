import { ServiceAccountKeyStatus, ServiceAccountStatus } from '@/api/generated/model'
import type { ProStatusTone } from '@/components/common/ProChip'

export const SERVICE_ACCOUNT_PERMISSIONS = {
  read: 'system:service_account:read',
  create: 'system:service_account:create',
  update: 'system:service_account:update',
  keyManage: 'system:service_account:key_manage',
} as const

export const SERVICE_ACCOUNT_DEFAULT_PAGE = 1
export const SERVICE_ACCOUNT_DEFAULT_PAGE_SIZE = 20
export const SERVICE_ACCOUNT_PAGE_SIZE_OPTIONS = [10, 20, 50, 100] as const
export const MAX_ACTIVE_KEYS_PER_ACCOUNT = 10

export const SERVICE_ACCOUNT_STATUS_META: Readonly<
  Record<ServiceAccountStatus, { label: string; tone: ProStatusTone }>
> = {
  [ServiceAccountStatus.enabled]: { label: '已启用', tone: 'success' },
  [ServiceAccountStatus.disabled]: { label: '已停用', tone: 'muted' },
}

export const SERVICE_ACCOUNT_KEY_STATUS_META: Readonly<
  Record<ServiceAccountKeyStatus | 'expired', { label: string; tone: ProStatusTone }>
> = {
  [ServiceAccountKeyStatus.active]: { label: '有效', tone: 'success' },
  expired: { label: '已过期', tone: 'warning' },
  [ServiceAccountKeyStatus.revoked]: { label: '已吊销', tone: 'danger' },
}

export const ROLE_DATA_SCOPE_LABELS: Readonly<Record<string, string>> = {
  all: '全部门',
  department_and_below: '本部门及下级',
  department: '仅本部门',
  self: '仅本人',
  custom_departments: '指定部门',
}
