import { TenantDisplayStatus } from '@/api/generated/model'

export type TenantStatusChipColor = 'accent' | 'success' | 'warning' | 'danger' | 'default'
export type TenantStatusChipVariant = 'soft' | 'primary'

export interface TenantStatusMeta {
  label: string
  chipColor: TenantStatusChipColor
  chipVariant: TenantStatusChipVariant
  dotClassName: string
}

export const TENANT_STATUS_META: Readonly<Record<TenantDisplayStatus, TenantStatusMeta>> = {
  [TenantDisplayStatus.provisioning]: {
    label: '开通中',
    chipColor: 'accent',
    chipVariant: 'soft',
    dotClassName: 'bg-accent',
  },
  [TenantDisplayStatus.ready]: {
    label: '已就绪',
    chipColor: 'success',
    chipVariant: 'soft',
    dotClassName: 'bg-success',
  },
  [TenantDisplayStatus.maintenance]: {
    label: '维护中',
    chipColor: 'warning',
    chipVariant: 'soft',
    dotClassName: 'bg-warning',
  },
  [TenantDisplayStatus.disabled]: {
    label: '已停用',
    chipColor: 'default',
    chipVariant: 'soft',
    dotClassName: 'bg-muted',
  },
  [TenantDisplayStatus.expired]: {
    label: '已到期',
    chipColor: 'danger',
    chipVariant: 'soft',
    dotClassName: 'bg-danger',
  },
  [TenantDisplayStatus.failed]: {
    label: '开通失败',
    chipColor: 'danger',
    chipVariant: 'primary',
    dotClassName: 'bg-danger-foreground',
  },
}

export interface TenantLifecycleActionVisibility {
  canViewProvisioning: boolean
  canRetryProvisioning: boolean
  canAbandonProvisioning: boolean
  canDisable: boolean
  canEnable: boolean
  canUpdatePlan: boolean
  canUpdateExpiry: boolean
}

/**
 * 严格对照后端 app/modules/tenants/service.py 状态机：
 * - 查看进度：任何已登记租户均可查看 6 步开通记录
 * - 续跑：仅 failed（开通失败）允许
 * - 放弃开通：仅 provisioning（开通中）与 failed（开通失败）允许
 * - 停用：仅 ready / maintenance / expired 允许（provisioning / failed 返回 409，disabled 已停用）
 * - 启用：仅 disabled 允许（provisioning / failed 返回 409）
 * - 改套餐 / 改到期：任何已登记租户均可操作
 */
export function getTenantLifecycleActionVisibility(status: TenantDisplayStatus): TenantLifecycleActionVisibility {
  const canRetryProvisioning = status === TenantDisplayStatus.failed
  const canAbandonProvisioning = status === TenantDisplayStatus.provisioning || status === TenantDisplayStatus.failed
  const canDisable =
    status === TenantDisplayStatus.ready ||
    status === TenantDisplayStatus.maintenance ||
    status === TenantDisplayStatus.expired
  const canEnable = status === TenantDisplayStatus.disabled

  return {
    canViewProvisioning: true,
    canRetryProvisioning,
    canAbandonProvisioning,
    canDisable,
    canEnable,
    canUpdatePlan: true,
    canUpdateExpiry: true,
  }
}
