import { SupportAccessStatus, SupportMaxFieldLevel } from '@/api/generated/model'
import type { ProChipColor } from '@/components/common/ProChip'

export const SUPPORT_PERMISSIONS = {
  read: 'support:access:read',
  manage: 'support:access:manage',
} as const

export const SUPPORT_DEFAULT_PAGE = 1
export const SUPPORT_DEFAULT_PAGE_SIZE = 20
export const SUPPORT_PAGE_SIZE_OPTIONS = [10, 20, 50, 100] as const
export const SUPPORT_DEFAULT_MAX_HOURS = 24

export const NON_DELEGATABLE_AUTH_PREFIXES: readonly string[] = ['role:', 'group:', 'grant:', 'approval:', 'support:']

export const SUPPORT_MAX_FIELD_LEVEL_LABELS: Readonly<Record<SupportMaxFieldLevel, string>> = {
  [SupportMaxFieldLevel.mask]: '脱敏（最高脱敏，禁止明文）',
  [SupportMaxFieldLevel.hide]: '隐藏（全部敏感字段隐藏）',
}

export const SUPPORT_MAX_FIELD_LEVEL_SHORT_LABELS: Readonly<Record<SupportMaxFieldLevel, string>> = {
  [SupportMaxFieldLevel.mask]: '最高脱敏',
  [SupportMaxFieldLevel.hide]: '全部隐藏',
}

export const SUPPORT_STATUS_META: Readonly<Record<SupportAccessStatus, { label: string; tone: ProChipColor }>> = {
  [SupportAccessStatus.active]: { label: '生效中', tone: 'success' },
  [SupportAccessStatus.expired]: { label: '已到期', tone: 'default' },
  [SupportAccessStatus.revoked]: { label: '已撤销', tone: 'danger' },
  [SupportAccessStatus.grantor_unavailable]: { label: '授权人不可用', tone: 'warning' },
}
