import {
  ProvisioningStepKey,
  ProvisioningStepStatus,
  TenantDisplayStatus,
  type TenantProvisioningStepItem,
} from '@/api/generated/model'
import { EMPTY_DISPLAY, formatNumber } from '@/lib/format'

export type ProvisioningStepChipColor = 'default' | 'accent' | 'success' | 'danger'

export interface ProvisioningStepStatusMeta {
  label: string
  chipColor: ProvisioningStepChipColor
  dotClassName: string
  badgeClassName: string
}

export const PROVISIONING_STEP_TITLE_MAP: Readonly<Record<ProvisioningStepKey, string>> = {
  [ProvisioningStepKey.create_database]: '创建租户数据库',
  [ProvisioningStepKey.migrate_database]: '执行租户库迁移',
  [ProvisioningStepKey.initialize_tenant]: '初始化租户数据',
  [ProvisioningStepKey.initial_admin_account]: '准备初始租户管理员账号',
  [ProvisioningStepKey.membership]: '建立租户成员关系与员工资料',
  [ProvisioningStepKey.mark_ready]: '标记租户已就绪',
}

export const PROVISIONING_STEP_STATUS_META: Readonly<Record<ProvisioningStepStatus, ProvisioningStepStatusMeta>> = {
  [ProvisioningStepStatus.pending]: {
    label: '待执行',
    chipColor: 'default',
    dotClassName: 'bg-muted',
    badgeClassName: 'border-separator bg-surface-secondary text-muted',
  },
  [ProvisioningStepStatus.running]: {
    label: '执行中',
    chipColor: 'accent',
    dotClassName: 'bg-accent',
    badgeClassName: 'border-accent-border bg-accent-soft text-accent-soft-foreground',
  },
  [ProvisioningStepStatus.succeeded]: {
    label: '已成功',
    chipColor: 'success',
    dotClassName: 'bg-success',
    badgeClassName: 'border-success-border bg-success-soft text-success-soft-foreground',
  },
  [ProvisioningStepStatus.failed]: {
    label: '已失败',
    chipColor: 'danger',
    dotClassName: 'bg-danger',
    badgeClassName: 'border-danger-border bg-danger-soft text-danger-soft-foreground',
  },
}

export function formatProvisioningDuration(
  startedAt: string | null | undefined,
  finishedAt: string | null | undefined,
): string {
  if (!startedAt) {
    return EMPTY_DISPLAY
  }

  const startMs = Date.parse(startedAt)
  if (Number.isNaN(startMs)) {
    return EMPTY_DISPLAY
  }

  if (!finishedAt) {
    return '执行中'
  }

  const endMs = Date.parse(finishedAt)
  if (Number.isNaN(endMs)) {
    return EMPTY_DISPLAY
  }

  const durationMs = Math.max(0, endMs - startMs)
  if (durationMs === 0) {
    return '0 秒'
  }

  if (durationMs < 1_000) {
    const subSeconds = durationMs / 1_000
    if (subSeconds < 0.01) {
      return '< 0.01 秒'
    }
    return `${formatNumber(subSeconds, { maximumFractionDigits: 2 })} 秒`
  }

  const totalSeconds = durationMs / 1_000
  if (totalSeconds < 60) {
    return `${formatNumber(totalSeconds, { maximumFractionDigits: 1 })} 秒`
  }

  const minutes = Math.floor(totalSeconds / 60)
  const remainingSeconds = totalSeconds - minutes * 60
  if (remainingSeconds < 0.05) {
    return `${formatNumber(minutes)} 分`
  }

  return `${formatNumber(minutes)} 分 ${formatNumber(remainingSeconds, { maximumFractionDigits: 1 })} 秒`
}

export function countCompletedProvisioningSteps(steps: readonly TenantProvisioningStepItem[]): number {
  return steps.filter((step) => step.status === ProvisioningStepStatus.succeeded).length
}

export function isProvisioningInProgress(status: TenantDisplayStatus | undefined): boolean {
  return status === TenantDisplayStatus.provisioning
}
