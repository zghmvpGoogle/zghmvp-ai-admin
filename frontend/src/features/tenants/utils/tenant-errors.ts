import { z } from 'zod'

import { ErrorCode, type ErrorResponseDetail } from '@/api/generated/model'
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

const validationFieldItemSchema = z.object({
  loc: z.array(z.union([z.string(), z.number()])),
  code: z.string().optional(),
  message: z.string().min(1),
})

const validationDetailSchema = z.object({
  fields: z.array(validationFieldItemSchema),
})

export interface TenantValidationFieldErrors<TField extends string> {
  fieldErrors: Partial<Record<TField, string>>
  unmatchedMessages: string[]
}

export function extractTenantValidationErrors<TField extends string>(
  detail: ErrorResponseDetail | undefined,
  allowedFields: readonly TField[],
): TenantValidationFieldErrors<TField> {
  const parsed = validationDetailSchema.safeParse(detail)
  if (!parsed.success) {
    return { fieldErrors: {}, unmatchedMessages: [] }
  }

  const allowedSet = new Set<string>(allowedFields)
  const grouped = new Map<TField, string[]>()
  const unmatchedMessages: string[] = []

  for (const item of parsed.data.fields) {
    let field: string | null = null
    if (item.loc[0] === 'body' && typeof item.loc[1] === 'string') {
      field = item.loc[1]
    } else if (typeof item.loc[0] === 'string') {
      field = item.loc[0]
    }

    if (field !== null && allowedSet.has(field)) {
      const typedField = field as TField
      const existing = grouped.get(typedField)
      if (existing) {
        existing.push(item.message)
      } else {
        grouped.set(typedField, [item.message])
      }
    } else {
      unmatchedMessages.push(item.message)
    }
  }

  const fieldErrors: Partial<Record<TField, string>> = {}
  for (const [field, messages] of grouped.entries()) {
    fieldErrors[field] = messages.join('；')
  }

  return { fieldErrors, unmatchedMessages }
}

export type TenantActionErrorResolution =
  | {
      kind: 'conflict'
      message: string
      shouldRefreshList: true
    }
  | {
      kind: 'not_found'
      message: string
      shouldRefreshList: true
    }
  | {
      kind: 'validation'
      message: string
      detail: ErrorResponseDetail | undefined
      shouldRefreshList: false
    }
  | {
      kind: 'error'
      message: string
      shouldRefreshList: false
    }

export function resolveTenantActionError(error: unknown): TenantActionErrorResolution | null {
  if (isGloballyHandledClientError(error)) {
    return null
  }

  if (error instanceof ApiError) {
    if (GLOBALLY_HANDLED_ERROR_CODES.has(error.code)) {
      return null
    }

    switch (error.code) {
      case ErrorCode.TENANT_STATE_CONFLICT:
        return {
          kind: 'conflict',
          message: '租户当前状态不允许该操作',
          shouldRefreshList: true,
        }
      case ErrorCode.NOT_FOUND:
        return {
          kind: 'not_found',
          message: '该租户不存在或已被清理，已自动刷新列表',
          shouldRefreshList: true,
        }
      case ErrorCode.VALIDATION_FAILED:
        return {
          kind: 'validation',
          message: '提交内容校验未通过，请检查输入后重试',
          detail: error.detail,
          shouldRefreshList: false,
        }
      case ErrorCode.RATE_LIMITED:
        return {
          kind: 'error',
          message: '操作过于频繁，请稍后重试',
          shouldRefreshList: false,
        }
      default:
        return {
          kind: 'error',
          message: '操作未能完成，请稍后重试',
          shouldRefreshList: false,
        }
    }
  }

  return {
    kind: 'error',
    message: '网络连接异常或服务暂不可用，请稍后重试',
    shouldRefreshList: false,
  }
}

export function resolveTenantListError(error: unknown): string {
  if (error instanceof ApiError) {
    switch (error.code) {
      case ErrorCode.PERMISSION_DENIED:
        return '当前账号无权查看租户列表'
      case ErrorCode.RATE_LIMITED:
        return '请求过于频繁，请稍后重试'
      case ErrorCode.INTERNAL_ERROR:
        return '服务暂时异常，请稍后点击重试'
      default:
        return '加载租户列表失败，请点击重试'
    }
  }

  return '网络连接异常，未能加载租户列表，请点击重试'
}

export function resolveEnabledPlansLoadError(error: unknown): string {
  if (error instanceof ApiError) {
    switch (error.code) {
      case ErrorCode.PERMISSION_DENIED:
        return '当前账号无权读取功能套餐列表'
      case ErrorCode.RATE_LIMITED:
        return '请求过于频繁，请稍后重试'
      case ErrorCode.INTERNAL_ERROR:
        return '加载功能套餐列表时服务异常，请点击重试'
      default:
        return '加载功能套餐列表失败，请点击重试'
    }
  }

  return '网络连接异常，未能加载功能套餐列表，请点击重试'
}

export function resolveAdminCandidatesSearchError(error: unknown): string {
  if (error instanceof ApiError) {
    switch (error.code) {
      case ErrorCode.VALIDATION_FAILED:
        return '搜索关键字长度须为 2–64 个字符'
      case ErrorCode.PERMISSION_DENIED:
        return '当前账号无权搜索候选平台账号'
      case ErrorCode.RATE_LIMITED:
        return '搜索过于频繁，请稍后重试'
      case ErrorCode.INTERNAL_ERROR:
        return '搜索候选账号时服务异常，请点击重试'
      default:
        return '搜索候选账号失败，请点击重试'
    }
  }

  return '网络连接异常，未能搜索候选账号，请点击重试'
}

export interface TenantProvisioningErrorResolution {
  isNotFound: boolean
  message: string
}

export function resolveTenantProvisioningError(error: unknown): TenantProvisioningErrorResolution {
  if (error instanceof ApiError) {
    switch (error.code) {
      case ErrorCode.NOT_FOUND:
        return {
          isNotFound: true,
          message: '该租户不存在或已被清理，已自动刷新列表',
        }
      case ErrorCode.PERMISSION_DENIED:
        return {
          isNotFound: false,
          message: '当前账号无权查看租户开通进度',
        }
      case ErrorCode.RATE_LIMITED:
        return {
          isNotFound: false,
          message: '请求过于频繁，请稍后点击刷新',
        }
      case ErrorCode.INTERNAL_ERROR:
        return {
          isNotFound: false,
          message: '加载开通进度时服务异常，请点击重试',
        }
      default:
        return {
          isNotFound: false,
          message: '加载开通进度失败，请点击重试',
        }
    }
  }

  return {
    isNotFound: false,
    message: '网络连接异常，未能加载开通进度，请点击重试',
  }
}
