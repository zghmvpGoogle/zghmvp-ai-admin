import { ErrorCode } from '@/api/generated/model'
import { parseValidationDetail } from '@/components/common/form-validation'
import { ApiError, isGloballyHandledClientError } from '@/lib/api-client'
import { formatNumber } from '@/lib/format'

export const SCHEME_CODE_REGEX = /^[a-z][a-z0-9_-]{1,31}$/

export interface ResolvedAssessmentError {
  message: string
  shouldRefresh?: boolean
  isVersionConflict?: boolean
  currentVersion?: number | null
  isPermissionDenied?: boolean
  isObjectNotFound?: boolean
}

export function extractAssessmentValidationFieldErrors(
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

function readCurrentVersionFromError(error: ApiError): number | null {
  const detail = error.detail
  if (detail && typeof detail === 'object' && typeof detail.current_version === 'number') {
    return detail.current_version
  }
  return null
}

export function resolveAssessmentActionError(
  error: unknown,
  options?: {
    expectedVersion?: number
    context?: 'scheme' | 'collaborators'
  },
): ResolvedAssessmentError | null {
  if (isGloballyHandledClientError(error)) {
    return null
  }
  if (!(error instanceof ApiError)) {
    return { message: '网络连接异常，操作未能完成，请检查网络后重试' }
  }

  switch (error.code) {
    case ErrorCode.AUTH_REQUIRED:
    case ErrorCode.AUTH_TOKEN_EXPIRED:
    case ErrorCode.AUTH_SESSION_REVOKED:
    case ErrorCode.AUTH_SESSION_STALE:
    case ErrorCode.PASSWORD_CHANGE_REQUIRED:
    case ErrorCode.TENANT_SELECTION_REQUIRED:
    case ErrorCode.TENANT_UNAVAILABLE:
    case ErrorCode.TENANT_MAINTENANCE:
    case ErrorCode.SYSTEM_MAINTENANCE:
    case ErrorCode.ANNOUNCEMENT_ACK_REQUIRED:
      return null
    case ErrorCode.OBJECT_VERSION_CONFLICT: {
      const currentVersion = readCurrentVersionFromError(error)
      const expectedVersion = options?.expectedVersion
      if (expectedVersion !== undefined && currentVersion !== null) {
        return {
          message: `方案版本冲突：当前提交基于 v${formatNumber(expectedVersion)}，服务端已更新至 v${formatNumber(currentVersion)}。请刷新最新数据后再重新编辑保存。`,
          shouldRefresh: true,
          isVersionConflict: true,
          currentVersion,
        }
      }
      if (currentVersion !== null) {
        return {
          message: `方案版本冲突：服务端最新版本号已变更为 v${formatNumber(currentVersion)}，请刷新最新数据后重试。`,
          shouldRefresh: true,
          isVersionConflict: true,
          currentVersion,
        }
      }
      if (expectedVersion !== undefined) {
        return {
          message: `方案版本冲突：当前编辑版本 v${formatNumber(expectedVersion)} 已过期，考核方案已被他人修改，请刷新最新数据后重试。`,
          shouldRefresh: true,
          isVersionConflict: true,
          currentVersion: null,
        }
      }
      return {
        message: '方案版本冲突：该考核方案已被他人修改，请刷新最新数据后重试。',
        shouldRefresh: true,
        isVersionConflict: true,
        currentVersion: null,
      }
    }
    case ErrorCode.PERMISSION_DENIED:
      return {
        message:
          options?.context === 'collaborators'
            ? '对象级授权拒绝：仅考核方案负责人或具备目标部门域方案管理权限的管理员可维护协作者。'
            : '权限不足或对象级授权拒绝：当前账号缺少目标部门域的方案管理权限，或仅具备该方案的只读协作权限。',
        isPermissionDenied: true,
      }
    case ErrorCode.NOT_FOUND:
      return {
        message: '目标考核方案不存在，或当前账号未被授予该方案的对象级访问权限。',
        shouldRefresh: true,
        isObjectNotFound: true,
      }
    case ErrorCode.PLAN_LIMIT_EXCEEDED:
      return {
        message: '当前租户功能套餐未开通考核方案功能，请联系平台管理员升级套餐。',
      }
    case ErrorCode.ASSESSMENT_STATE_CONFLICT:
      return {
        message: '当前考核方案状态不允许执行该操作，请刷新后核对最新状态。',
        shouldRefresh: true,
      }
    case ErrorCode.VALIDATION_FAILED:
      return {
        message: '输入参数校验未通过，请核对表单提示后重试。',
      }
    default:
      return {
        message: '考核方案操作未能完成，请稍后重试。',
      }
  }
}

export function resolveAssessmentPageLoadError(error: unknown): {
  title: string
  description: string
  kind: 'permission' | 'not_found' | 'plan' | 'generic'
} {
  if (error instanceof ApiError) {
    if (error.code === ErrorCode.PERMISSION_DENIED) {
      return {
        kind: 'permission',
        title: '无权访问该考核方案',
        description: '当前账号缺少访问该考核方案所需的功能权限或部门域授权，请联系租户管理员确认权限配置。',
      }
    }
    if (error.code === ErrorCode.NOT_FOUND) {
      return {
        kind: 'not_found',
        title: '无法访问该考核方案',
        description:
          '该考核方案不存在，或当前账号未被授予该方案的对象级访问权限（仅方案负责人、部门域管理者与受邀协作者可查看）。',
      }
    }
    if (error.code === ErrorCode.PLAN_LIMIT_EXCEEDED) {
      return {
        kind: 'plan',
        title: '当前套餐未开通考核方案功能',
        description: '当前租户功能套餐不包含考核方案权限，请联系平台管理员调整套餐配置。',
      }
    }
  }
  return {
    kind: 'generic',
    title: '加载考核方案详情失败',
    description: '获取考核方案信息时发生异常，请检查网络后点击重试。',
  }
}
