import {
  AccessReviewCampaignStatus,
  AccessReviewDecision,
  AccessReviewGrantKind,
  AccessReviewTriggerMode,
  ErrorCode,
} from '@/api/generated/model'
import type { ProChipColor, ProStatusTone } from '@/components/common/ProChip'
import { ApiError } from '@/lib/api-client'

export const ACCESS_REVIEW_PERMISSIONS = {
  read: 'auth:access_review:read',
  manage: 'auth:access_review:manage',
  decide: 'auth:access_review:decide',
} as const

export const ACCESS_REVIEW_DEFAULT_PAGE = 1
export const ACCESS_REVIEW_DEFAULT_PAGE_SIZE = 20
export const ACCESS_REVIEW_PAGE_SIZE_OPTIONS = [10, 20, 50, 100] as const

export interface AccessReviewStatusMeta {
  readonly label: string
  readonly dotTone: ProStatusTone
  readonly chipTone: ProChipColor
}

export const ACCESS_REVIEW_CAMPAIGN_STATUS_META: Readonly<Record<AccessReviewCampaignStatus, AccessReviewStatusMeta>> =
  {
    [AccessReviewCampaignStatus.in_progress]: {
      label: '复核中',
      dotTone: 'warning',
      chipTone: 'warning',
    },
    [AccessReviewCampaignStatus.completed]: {
      label: '已完成',
      dotTone: 'success',
      chipTone: 'success',
    },
    [AccessReviewCampaignStatus.cancelled]: {
      label: '已取消',
      dotTone: 'muted',
      chipTone: 'default',
    },
  }

export const ACCESS_REVIEW_TRIGGER_MODE_LABELS: Readonly<Record<AccessReviewTriggerMode, string>> = {
  [AccessReviewTriggerMode.scheduled]: '定时生成',
  [AccessReviewTriggerMode.manual]: '手动发起',
}

export const ACCESS_REVIEW_GRANT_KIND_LABELS: Readonly<Record<AccessReviewGrantKind, string>> = {
  [AccessReviewGrantKind.role_assignment]: '角色授权',
  [AccessReviewGrantKind.group_membership]: '用户组成员',
  [AccessReviewGrantKind.direct_grant]: '直接授权',
}

export const ACCESS_REVIEW_DECISION_META: Readonly<Record<AccessReviewDecision, AccessReviewStatusMeta>> = {
  [AccessReviewDecision.pending]: {
    label: '待复核',
    dotTone: 'warning',
    chipTone: 'warning',
  },
  [AccessReviewDecision.retain]: {
    label: '已保留',
    dotTone: 'success',
    chipTone: 'success',
  },
  [AccessReviewDecision.revoke]: {
    label: '已收回',
    dotTone: 'danger',
    chipTone: 'danger',
  },
}

export function getSubjectTypeLabel(subjectType: string): string {
  return subjectType === 'service' ? '服务账号' : '成员'
}

export function buildDefaultQuarterPeriodCode(date: Date = new Date()): string {
  const year = date.getFullYear()
  const quarter = Math.floor(date.getMonth() / 3) + 1
  return `${String(year)}-Q${String(quarter)}`
}

/**
 * 仅按后端稳定错误码映射权限复核提示文案，严禁解析后端 message 文本。
 */
export function resolveAccessReviewError(error: unknown, fallback: string): string {
  if (!(error instanceof ApiError)) {
    return fallback
  }
  switch (error.code) {
    case ErrorCode.PERMISSION_DENIED:
      return '无权执行该复核操作（禁止复核本人的权限条目或超出您的部门管理范围）'
    case ErrorCode.LAST_TENANT_ADMIN:
      return '无法收回最后一名可用租户管理员的内置管理员角色，请先指定其他管理员'
    case ErrorCode.OBJECT_VERSION_CONFLICT:
      return '复核批次已被其他人更新，请刷新后重试'
    case ErrorCode.ACCESS_REVIEW_STATE_CONFLICT:
      return '复核批次或条目当前状态不允许此操作，请刷新列表核对最新进度'
    case ErrorCode.NOT_FOUND:
      return '未找到对应的复核批次或复核条目'
    case ErrorCode.VALIDATION_FAILED:
      return '提交的参数不符合校验规则，请检查输入后重试'
    case ErrorCode.TENANT_MAINTENANCE:
      return '当前租户处于维护模式，暂不支持写操作'
    default:
      return fallback
  }
}
