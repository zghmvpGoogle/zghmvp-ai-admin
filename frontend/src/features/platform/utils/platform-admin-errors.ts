import { ErrorCode } from '@/api/generated/model'
import { ApiError, isGloballyHandledClientError } from '@/lib/api-client'

const GLOBALLY_HANDLED_ERROR_CODES = new Set<ErrorCode>([
  ErrorCode.AUTH_REQUIRED,
  ErrorCode.AUTH_TOKEN_EXPIRED,
  ErrorCode.AUTH_SESSION_REVOKED,
  ErrorCode.AUTH_SESSION_STALE,
  ErrorCode.PASSWORD_CHANGE_REQUIRED,
  ErrorCode.TENANT_SELECTION_REQUIRED,
  ErrorCode.PERMISSION_DENIED,
])

export interface PlatformAdminActionErrorResolution {
  message: string
  shouldRefreshList: boolean
}

export function resolvePlatformAdminActionError(error: unknown): PlatformAdminActionErrorResolution | null {
  if (isGloballyHandledClientError(error)) {
    return null
  }

  if (error instanceof ApiError) {
    if (GLOBALLY_HANDLED_ERROR_CODES.has(error.code)) {
      return null
    }

    switch (error.code) {
      case ErrorCode.LAST_PLATFORM_ADMIN:
        return {
          message: '系统至少需要保留 1 名可用平台管理员，无法执行该操作',
          shouldRefreshList: false,
        }
      case ErrorCode.NOT_FOUND:
        return {
          message: '该平台管理员不存在或已被变更，已自动刷新列表',
          shouldRefreshList: true,
        }
      case ErrorCode.VALIDATION_FAILED:
        return {
          message: '请求参数无效，请刷新页面后重试',
          shouldRefreshList: false,
        }
      case ErrorCode.RATE_LIMITED:
        return {
          message: '操作过于频繁，请稍后重试',
          shouldRefreshList: false,
        }
      default:
        return {
          message: '操作未能完成，请稍后重试',
          shouldRefreshList: false,
        }
    }
  }

  return {
    message: '网络连接异常或服务暂不可用，请稍后重试',
    shouldRefreshList: false,
  }
}

export function resolvePlatformAdminListError(error: unknown): string {
  if (error instanceof ApiError) {
    switch (error.code) {
      case ErrorCode.PERMISSION_DENIED:
        return '当前账号无权查看平台管理员列表'
      case ErrorCode.RATE_LIMITED:
        return '请求过于频繁，请稍后重试'
      case ErrorCode.INTERNAL_ERROR:
        return '服务暂时异常，请稍后点击重试'
      default:
        return '加载平台管理员列表失败，请点击重试'
    }
  }

  return '网络连接异常，未能加载平台管理员列表，请点击重试'
}
