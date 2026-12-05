import type { FieldErrors, FieldPath, FieldValues, Resolver, UseFormSetError } from 'react-hook-form'
import { z } from 'zod'

import type { ChangePasswordRequest, ErrorResponseDetail, LoginRequest } from '@/api/generated/model'
import { ChangePasswordBody, LoginBody } from '@/api/generated/zod/session/session.zod'

const validationFieldItemSchema = z.object({
  loc: z.array(z.union([z.string(), z.number()])),
  code: z.string().optional(),
  message: z.string().min(1),
})

const validationDetailSchema = z.object({
  fields: z.array(validationFieldItemSchema),
})

const rateLimitedDetailSchema = z.object({
  retry_after_seconds: z.number().int().positive(),
})

type FieldMessagesMap<TFieldValues extends FieldValues> = Readonly<
  Record<
    keyof TFieldValues & string,
    {
      required: string
      tooLong: string
      invalid?: string
    }
  >
>

export const LOGIN_FIELD_MESSAGES: FieldMessagesMap<LoginRequest> = {
  login: {
    required: '请输入账号（用户名或邮箱）',
    tooLong: '账号长度不能超过 320 个字符',
  },
  password: {
    required: '请输入密码',
    tooLong: '密码长度不能超过 256 个字符',
  },
}

export const CHANGE_PASSWORD_FIELD_MESSAGES: FieldMessagesMap<ChangePasswordRequest> = {
  current_password: {
    required: '请输入当前密码',
    tooLong: '当前密码长度不能超过 256 个字符',
  },
  new_password: {
    required: '请输入新密码',
    tooLong: '新密码长度不能超过 256 个字符',
  },
  new_password_confirm: {
    required: '请再次输入新密码',
    tooLong: '确认新密码长度不能超过 256 个字符',
  },
}

function createChineseZodResolver<TFieldValues extends FieldValues>(
  schema: z.ZodType<TFieldValues>,
  messages: FieldMessagesMap<TFieldValues>,
  transformBeforeParse?: (values: TFieldValues) => TFieldValues,
): Resolver<TFieldValues> {
  return (rawValues) => {
    const candidate = transformBeforeParse ? transformBeforeParse(rawValues) : rawValues
    const parsed = schema.safeParse(candidate)

    if (parsed.success) {
      return {
        values: parsed.data,
        errors: {},
      }
    }

    const fieldErrors: Record<string, { type: string; message: string }> = {}
    for (const issue of parsed.error.issues) {
      const key = typeof issue.path[0] === 'string' ? issue.path[0] : null
      if (key === null || !(key in messages) || key in fieldErrors) {
        continue
      }
      const fieldMsg = messages[key as keyof TFieldValues & string]
      let message = fieldMsg.invalid ?? fieldMsg.required
      if (issue.code === 'too_small') {
        message = fieldMsg.required
      } else if (issue.code === 'too_big') {
        message = fieldMsg.tooLong
      }
      fieldErrors[key] = {
        type: issue.code,
        message,
      }
    }

    return {
      values: {},
      errors: fieldErrors as FieldErrors<TFieldValues>,
    }
  }
}

export const loginFormResolver = createChineseZodResolver<LoginRequest>(LoginBody, LOGIN_FIELD_MESSAGES, (values) => ({
  login: values.login.trim(),
  password: values.password,
}))

export const changePasswordFormResolver = createChineseZodResolver<ChangePasswordRequest>(
  ChangePasswordBody,
  CHANGE_PASSWORD_FIELD_MESSAGES,
)

export interface ValidationFieldError {
  field: string | null
  message: string
}

export function extractValidationFieldErrors(detail: ErrorResponseDetail | undefined): ValidationFieldError[] {
  const parsed = validationDetailSchema.safeParse(detail)
  if (!parsed.success) {
    return []
  }

  return parsed.data.fields.map((item) => {
    let field: string | null = null
    if (item.loc[0] === 'body' && typeof item.loc[1] === 'string') {
      field = item.loc[1]
    } else if (typeof item.loc[0] === 'string') {
      field = item.loc[0]
    }
    return {
      field,
      message: item.message,
    }
  })
}

export function applyServerValidationErrors<TFieldValues extends FieldValues>(
  detail: ErrorResponseDetail | undefined,
  allowedFields: readonly (FieldPath<TFieldValues> & string)[],
  setError: UseFormSetError<TFieldValues>,
): { appliedCount: number; unmatchedMessages: string[] } {
  const allowedSet = new Set<string>(allowedFields)
  const grouped = new Map<string, string[]>()
  const unmatchedMessages: string[] = []

  for (const item of extractValidationFieldErrors(detail)) {
    if (item.field !== null && allowedSet.has(item.field)) {
      const existing = grouped.get(item.field)
      if (existing) {
        existing.push(item.message)
      } else {
        grouped.set(item.field, [item.message])
      }
    } else {
      unmatchedMessages.push(item.message)
    }
  }

  let appliedCount = 0
  for (const [field, messages] of grouped.entries()) {
    setError(field as FieldPath<TFieldValues>, {
      type: 'server',
      message: messages.join('；'),
    })
    appliedCount += 1
  }

  return { appliedCount, unmatchedMessages }
}

const zhIntegerFormatter = new Intl.NumberFormat('zh-CN')

export function extractRetryAfterSeconds(detail: ErrorResponseDetail | undefined): number | null {
  const parsed = rateLimitedDetailSchema.safeParse(detail)
  return parsed.success ? parsed.data.retry_after_seconds : null
}

export function formatRateLimitedMessage(detail: ErrorResponseDetail | undefined): string {
  const seconds = extractRetryAfterSeconds(detail)
  if (seconds === null) {
    return '登录失败次数过多，请稍后再试'
  }

  if (seconds >= 60) {
    const minutes = Math.floor(seconds / 60)
    const remainingSeconds = seconds % 60
    const formattedMinutes = zhIntegerFormatter.format(minutes)
    const formattedSeconds = zhIntegerFormatter.format(seconds)
    if (remainingSeconds === 0) {
      return `登录失败次数过多，请 ${formattedMinutes} 分钟（${formattedSeconds} 秒）后再试`
    }
    const formattedRemainder = zhIntegerFormatter.format(remainingSeconds)
    return `登录失败次数过多，请 ${formattedMinutes} 分 ${formattedRemainder} 秒后再试`
  }

  return `登录失败次数过多，请 ${zhIntegerFormatter.format(seconds)} 秒后再试`
}
