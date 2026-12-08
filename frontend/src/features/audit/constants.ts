import { AuditActorType, AuditOutcome, TenantAuditActorType, TenantAuditCategory } from '@/api/generated/model'
import type { ProChipColor, ProStatusTone } from '@/components/common/ProChip'

export const AUDIT_PERMISSIONS = {
  platformRead: 'platform:audit:read',
  platformExport: 'platform:audit:export',
  tenantRead: 'audit:log:read',
  tenantExport: 'audit:log:export',
} as const

export const AUDIT_DEFAULT_RANGE_DAYS = 7
export const AUDIT_MAX_RANGE_DAYS = 366
export const AUDIT_DEFAULT_PAGE = 1
export const AUDIT_DEFAULT_PAGE_SIZE = 20
export const AUDIT_MAX_PAGE_SIZE = 100
export const AUDIT_PAGE_SIZE_OPTIONS = [10, 20, 50, 100] as const

export const TENANT_AUDIT_CATEGORY_TABS: ReadonlyArray<{ id: TenantAuditCategory; label: string }> = [
  { id: TenantAuditCategory.operation, label: '操作审计' },
  { id: TenantAuditCategory.authorization, label: '授权审计' },
  { id: TenantAuditCategory.data_access, label: '数据访问审计' },
]

export const TENANT_AUDIT_CATEGORY_LABELS: Readonly<Record<TenantAuditCategory, string>> = {
  [TenantAuditCategory.operation]: '操作审计',
  [TenantAuditCategory.authorization]: '授权审计',
  [TenantAuditCategory.data_access]: '数据访问审计',
}

export const AUDIT_OUTCOME_META: Readonly<
  Record<AuditOutcome, { label: string; dotTone: ProStatusTone; chipTone: ProChipColor }>
> = {
  [AuditOutcome.allowed]: {
    label: '允许',
    dotTone: 'success',
    chipTone: 'success',
  },
  [AuditOutcome.denied]: {
    label: '拒绝',
    dotTone: 'danger',
    chipTone: 'danger',
  },
}

export const PLATFORM_ACTOR_TYPE_LABELS: Readonly<Record<AuditActorType, string>> = {
  [AuditActorType.account]: '平台账号',
  [AuditActorType.cli]: '运维命令',
  [AuditActorType.system]: '系统任务',
}

export const TENANT_ACTOR_TYPE_LABELS: Readonly<Record<TenantAuditActorType, string>> = {
  [TenantAuditActorType.account]: '租户成员',
  [TenantAuditActorType.system]: '系统任务',
}
