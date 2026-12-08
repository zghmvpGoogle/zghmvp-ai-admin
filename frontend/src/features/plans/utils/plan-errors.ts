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

export interface PlanStatusActionErrorResolution {
  message: string
  shouldRefreshList: boolean
}

export type PlanSubmitErrorResolution =
  | { type: 'validation_failed' }
  | { type: 'version_conflict'; message: string }
  | { type: 'not_found'; message: string }
  | { type: 'general'; message: string }

export function resolvePlanListError(error: unknown): string {
  if (error instanceof ApiError) {
    switch (error.code) {
      case ErrorCode.PERMISSION_DENIED:
        return '当前账号无权查看功能套餐列表'
      case ErrorCode.RATE_LIMITED:
        return '请求过于频繁，请稍后重试'
      case ErrorCode.INTERNAL_ERROR:
        return '服务暂时异常，请稍后点击重试'
      default:
        return '加载功能套餐列表失败，请点击重试'
    }
  }

  return '网络连接异常，未能加载功能套餐列表，请点击重试'
}

export function resolvePlanDetailError(error: unknown): { message: string; isNotFound: boolean } {
  if (error instanceof ApiError) {
    switch (error.code) {
      case ErrorCode.NOT_FOUND:
        return { message: '该功能套餐不存在或已被删除', isNotFound: true }
      case ErrorCode.PERMISSION_DENIED:
        return { message: '当前账号无权查看功能套餐详情', isNotFound: false }
      case ErrorCode.RATE_LIMITED:
        return { message: '请求过于频繁，请稍后重试', isNotFound: false }
      case ErrorCode.INTERNAL_ERROR:
        return { message: '服务暂时异常，请稍后重试', isNotFound: false }
      default:
        return { message: '加载功能套餐详情失败，请稍后重试', isNotFound: false }
    }
  }

  return { message: '网络连接异常，未能加载功能套餐详情，请稍后重试', isNotFound: false }
}

export function resolvePlanPermissionOptionsError(error: unknown): string {
  if (error instanceof ApiError) {
    switch (error.code) {
      case ErrorCode.PERMISSION_DENIED:
        return '当前账号无权读取可选功能权限列表'
      case ErrorCode.RATE_LIMITED:
        return '请求过于频繁，请稍后重试'
      case ErrorCode.INTERNAL_ERROR:
        return '服务暂时异常，未能加载可选功能权限，请稍后重试'
      default:
        return '加载可选功能权限失败，请点击重试'
    }
  }

  return '网络连接异常，未能加载可选功能权限，请点击重试'
}

export function resolvePlanStatusActionError(error: unknown): PlanStatusActionErrorResolution | null {
  if (isGloballyHandledClientError(error)) {
    return null
  }

  if (error instanceof ApiError) {
    if (GLOBALLY_HANDLED_ERROR_CODES.has(error.code)) {
      return null
    }

    switch (error.code) {
      case ErrorCode.NOT_FOUND:
        return {
          message: '该功能套餐不存在或已被变更，已自动刷新列表',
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
          message: '更新功能套餐状态失败，请稍后重试',
          shouldRefreshList: false,
        }
    }
  }

  return {
    message: '网络连接异常或服务暂不可用，请稍后重试',
    shouldRefreshList: false,
  }
}

export function resolvePlanSubmitError(error: unknown): PlanSubmitErrorResolution | null {
  if (isGloballyHandledClientError(error)) {
    return null
  }

  if (error instanceof ApiError) {
    if (GLOBALLY_HANDLED_ERROR_CODES.has(error.code)) {
      return null
    }

    switch (error.code) {
      case ErrorCode.VALIDATION_FAILED:
        return { type: 'validation_failed' }
      case ErrorCode.OBJECT_VERSION_CONFLICT:
        return {
          type: 'version_conflict',
          message: '已被他人修改，请刷新后重试',
        }
      case ErrorCode.NOT_FOUND:
        return {
          type: 'not_found',
          message: '该功能套餐不存在或已被删除，已刷新列表',
        }
      case ErrorCode.RATE_LIMITED:
        return {
          type: 'general',
          message: '操作过于频繁，请稍后重试',
        }
      default:
        return {
          type: 'general',
          message: '保存功能套餐失败，请稍后重试',
        }
    }
  }

  return {
    type: 'general',
    message: '网络连接异常或服务暂不可用，请稍后重试',
  }
}
