import {
  ApprovalAction,
  ApprovalMineFilter,
  ApprovalScope,
  ApprovalStatus,
  ErrorCode,
  type ApprovalListItem,
} from '@/api/generated/model'
import {
  APPROVALS_DEFAULT_PAGE,
  APPROVALS_DEFAULT_PAGE_SIZE,
  CANNOT_APPROVE_REASON_LABELS,
} from '@/features/approvals/constants'
import { ApiError, isGloballyHandledClientError } from '@/lib/api-client'

export type ApprovalsTabKey = 'to_review' | 'initiated' | 'all'

export interface ApprovalsSearchParams {
  tab: ApprovalsTabKey
  status?: ApprovalStatus
  scope?: ApprovalScope
  approval_id?: string
  page: number
  page_size: number
}

const VALID_TABS = new Set<string>(['to_review', 'initiated', 'all'])
const VALID_STATUSES = new Set<string>(Object.values(ApprovalStatus))
const VALID_SCOPES = new Set<string>(Object.values(ApprovalScope))

function toPositiveInt(raw: unknown, fallback: number, max = 200): number {
  const num = typeof raw === 'number' ? raw : typeof raw === 'string' ? Number.parseInt(raw, 10) : Number.NaN
  if (!Number.isFinite(num) || num < 1) {
    return fallback
  }
  return Math.min(Math.floor(num), max)
}

const UUID_PARAM_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i

export function validateApprovalsSearchParams(raw: Record<string, unknown>): ApprovalsSearchParams {
  const rawTab = typeof raw.tab === 'string' && VALID_TABS.has(raw.tab) ? (raw.tab as ApprovalsTabKey) : 'to_review'
  const rawStatus =
    typeof raw.status === 'string' && VALID_STATUSES.has(raw.status) ? (raw.status as ApprovalStatus) : undefined
  const rawScope =
    typeof raw.scope === 'string' && VALID_SCOPES.has(raw.scope) ? (raw.scope as ApprovalScope) : undefined
  const rawApprovalId =
    typeof raw.approval_id === 'string' && UUID_PARAM_RE.test(raw.approval_id.trim())
      ? raw.approval_id.trim()
      : undefined

  return {
    tab: rawTab,
    ...(rawStatus ? { status: rawStatus } : {}),
    ...(rawScope ? { scope: rawScope } : {}),
    ...(rawApprovalId ? { approval_id: rawApprovalId } : {}),
    page: toPositiveInt(raw.page, APPROVALS_DEFAULT_PAGE, 10_000),
    page_size: toPositiveInt(raw.page_size, APPROVALS_DEFAULT_PAGE_SIZE, 200),
  }
}

export function tabToMineFilter(tab: ApprovalsTabKey): ApprovalMineFilter | undefined {
  if (tab === 'to_review') {
    return ApprovalMineFilter.to_review
  }
  if (tab === 'initiated') {
    return ApprovalMineFilter.initiated
  }
  return undefined
}

export function formatApprovalTargetSummary(
  item: Pick<ApprovalListItem, 'action' | 'target_snapshot' | 'target_key' | 'tenant_name' | 'tenant_code'>,
): string {
  const snap = item.target_snapshot as Record<string, unknown>
  const str = (key: string): string => {
    const val = snap[key]
    return typeof val === 'string' && val.trim() ? val.trim() : ''
  }

  switch (item.action) {
    case ApprovalAction.ban_platform_account: {
      const displayName = str('display_name')
      const username = str('username')
      if (displayName && username) {
        return `${displayName}（${username}）`
      }
      return displayName || username || item.target_key
    }
    case ApprovalAction.delete_tenant: {
      const name = str('tenant_name') || str('name') || item.tenant_name || ''
      const code = str('tenant_code') || str('code') || item.tenant_code || ''
      if (name && code) {
        return `${name}（${code}）`
      }
      return name || code || item.target_key
    }
    case ApprovalAction.grant_tenant_admin: {
      const displayName = str('display_name') || str('employee_display_name')
      const username = str('username')
      const empNo = str('employee_no')
      const suffix = username || empNo
      if (displayName && suffix) {
        return `${displayName}（${suffix}）`
      }
      return displayName || suffix || item.target_key
    }
    case ApprovalAction.tenant_full_export: {
      const ds = str('data_source')
      return ds === 'users.employees' ? '全租户员工数据（users.employees）' : ds || '租户全量归档导出'
    }
    case ApprovalAction.publish_assessment_formula: {
      const schemeName = str('scheme_name') || str('scheme_code')
      const effectiveMonth = str('effective_month')
      const versionNo = typeof snap.version_no === 'number' ? `v${String(snap.version_no)}` : ''
      const suffix = [effectiveMonth, versionNo].filter(Boolean).join(' ')
      if (schemeName && suffix) {
        return `${schemeName}（${suffix}）`
      }
      return schemeName || item.target_key
    }
  }
}

export function resolveCannotApproveReason(reason: string | null | undefined): string {
  if (!reason) {
    return '当前账号不可审批该高危申请。'
  }
  return CANNOT_APPROVE_REASON_LABELS[reason] ?? `当前不可审批（原因：${reason}）`
}

export interface ApprovalErrorResolution {
  message: string
  shouldRefresh: boolean
}

export function resolveApprovalError(error: unknown): ApprovalErrorResolution | null {
  if (isGloballyHandledClientError(error)) {
    return null
  }
  if (error instanceof ApiError) {
    switch (error.code) {
      case ErrorCode.AUTH_REQUIRED:
      case ErrorCode.AUTH_SESSION_REVOKED:
      case ErrorCode.AUTH_SESSION_STALE:
      case ErrorCode.PASSWORD_CHANGE_REQUIRED:
      case ErrorCode.TENANT_SELECTION_REQUIRED:
      case ErrorCode.TENANT_UNAVAILABLE:
      case ErrorCode.TENANT_MAINTENANCE:
        return null
      case ErrorCode.APPROVAL_SELF_REVIEW: {
        const reason = typeof error.detail?.reason === 'string' ? error.detail.reason : null
        return {
          message:
            (reason && CANNOT_APPROVE_REASON_LABELS[reason]) ||
            '不满足双人独立复核要求：严禁自审或在 24 小时独立性窗口内互审，请由其他可用管理员复核。',
          shouldRefresh: true,
        }
      }
      case ErrorCode.SOD_CONFLICT:
        return {
          message:
            '职责分离（SoD）冲突拦截：该操作违反租户职责分离互斥规则，不可由同一非管理员员工同时持有冲突权限，请先核查职责分离配置。',
          shouldRefresh: true,
        }
      case ErrorCode.ASSESSMENT_STATE_CONFLICT:
        return {
          message:
            '考核公式状态冲突：目标公式版本可能已不在待审批状态、定义哈希已变更或未满足确认与试算门禁，请刷新核对最新状态。',
          shouldRefresh: true,
        }
      case ErrorCode.PERMISSION_DENIED:
        return {
          message: '权限不足：当前账号不具备执行该高危审批操作所需的管理员资格或权限码。',
          shouldRefresh: true,
        }
      case ErrorCode.APPROVAL_STATE_CONFLICT: {
        const reason = typeof error.detail?.reason === 'string' ? error.detail.reason : null
        if (reason === 'duplicate_pending') {
          return {
            message: '该目标已存在待审批的高危申请，请勿重复发起',
            shouldRefresh: true,
          }
        }
        if (reason === 'cli_required') {
          return {
            message: '该单锁定为单首管命令行复核模式，网页端不可审批，请使用服务器 CLI 命令完成复核',
            shouldRefresh: true,
          }
        }
        if (reason === 'platform_review_required') {
          return {
            message: '该补位单需由平台管理员在平台高危审批中心复核',
            shouldRefresh: true,
          }
        }
        if (reason === 'expired') {
          return {
            message: '该审批单已过期，状态已刷新',
            shouldRefresh: true,
          }
        }
        return {
          message: error.response.message || '审批单状态已变化，已为您刷新最新详情',
          shouldRefresh: true,
        }
      }
      case ErrorCode.APPROVAL_NO_SECOND_APPROVER: {
        const reason = typeof error.detail?.reason === 'string' ? error.detail.reason : null
        if (reason === 'single_tenant_admin') {
          return {
            message: '当前仅有 1 名可用租户管理员，不存在可用的第二审批人，请先完成第二名管理员补位后再发起高危审批。',
            shouldRefresh: false,
          }
        }
        if (reason === 'no_other_platform_admin') {
          return {
            message: '当前无其他可用平台管理员可执行跨层级复核，请先通过服务器命令补充平台管理员。',
            shouldRefresh: false,
          }
        }
        return {
          message: '当前不存在可用的第二审批人，请先完成第二名管理员补位后再发起高危审批。',
          shouldRefresh: false,
        }
      }
      case ErrorCode.OBJECT_VERSION_CONFLICT:
        return {
          message: '审批单已被其他管理员更新，已为您刷新最新状态',
          shouldRefresh: true,
        }
      case ErrorCode.LAST_PLATFORM_ADMIN:
        return {
          message: '无法对平台最后一名可用平台管理员发起封禁申请',
          shouldRefresh: false,
        }
      case ErrorCode.TENANT_STATE_CONFLICT:
        return {
          message: error.response.message || '仅允许对已停用的已就绪租户发起删除申请',
          shouldRefresh: true,
        }
      case ErrorCode.NOT_FOUND:
        return {
          message: error.response.message || '目标对象或审批单不存在',
          shouldRefresh: true,
        }
      case ErrorCode.EXPORT_STALE: {
        const reason = typeof error.detail?.reason === 'string' ? error.detail.reason : null
        if (reason === 'already_downloaded') {
          return {
            message: '该全量归档导出文件仅允许下载一次，目前已下载过，不可重复下载',
            shouldRefresh: true,
          }
        }
        return {
          message: error.response.message || '导出文件权限已变化或已失效',
          shouldRefresh: true,
        }
      }
      case ErrorCode.EXPORT_NOT_READY:
        return {
          message: '全量归档导出文件仍在后台生成中，请稍后刷新详情后再下载',
          shouldRefresh: true,
        }
      default:
        return {
          message: error.response.message || '高危审批操作失败，请稍后重试',
          shouldRefresh: false,
        }
    }
  }
  return {
    message: '网络连接异常，请稍后重试',
    shouldRefresh: false,
  }
}
