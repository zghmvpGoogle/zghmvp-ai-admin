import type { FieldError, FieldErrors, FieldPath, Resolver, ResolverResult, UseFormSetError } from 'react-hook-form'
import { z } from 'zod'

import type { CreateTenantRequest, ErrorResponseDetail } from '@/api/generated/model'
import {
  CreateTenantBody,
  createTenantBodyCodeMax,
  createTenantBodyCodeMin,
  createTenantBodyNameMax,
} from '@/api/generated/zod/tenants/tenants.zod'
import { validateTenantExpiryInput } from '@/features/tenants/utils/expiry-datetime'
import { formatNumber } from '@/lib/format'

export type InitialAdminMode = 'existing' | 'new'

export interface CreateTenantInitialAdminFormValues {
  mode: InitialAdminMode
  account_id: string
  username: string
  display_name: string
  email: string
}

export interface CreateTenantFormValues {
  code: string
  name: string
  plan_id: string
  expires_at: string
  initial_admin: CreateTenantInitialAdminFormValues
}

const USERNAME_PATTERN = /^[A-Za-z0-9_.-]{3,32}$/
const EMAIL_BASIC_PATTERN = /^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/
const MAX_DISPLAY_NAME_LENGTH = 100
const MAX_EMAIL_LENGTH = 320

const validationFieldItemSchema = z.object({
  loc: z.array(z.union([z.string(), z.number()])),
  code: z.string().optional(),
  message: z.string().min(1),
})

const validationDetailSchema = z.object({
  fields: z.array(validationFieldItemSchema),
})

export function buildDefaultCreateTenantFormValues(): CreateTenantFormValues {
  return {
    code: '',
    name: '',
    plan_id: '',
    expires_at: '',
    initial_admin: {
      mode: 'existing',
      account_id: '',
      username: '',
      display_name: '',
      email: '',
    },
  }
}

export interface CreateTenantResolverOptions {
  expiryBadInput?: boolean
  now?: () => number
}

export function createTenantFormResolver(options?: CreateTenantResolverOptions): Resolver<CreateTenantFormValues> {
  return (rawValues): ResolverResult<CreateTenantFormValues> => {
    const errors: FieldErrors<CreateTenantFormValues> = {}
    const initialAdminErrors: Partial<Record<keyof CreateTenantInitialAdminFormValues, FieldError>> = {}

    const code = rawValues.code
    if (code.length === 0) {
      errors.code = { type: 'too_small', message: '请输入租户编码' }
    }

    const trimmedName = rawValues.name.trim()
    if (rawValues.name.includes('\u0000')) {
      errors.name = { type: 'validate', message: '租户名称不能包含非法空字符' }
    } else if (trimmedName.length === 0) {
      errors.name = { type: 'too_small', message: '请输入租户名称' }
    }

    if (rawValues.plan_id.trim().length === 0) {
      errors.plan_id = { type: 'required', message: '请选择绑定功能套餐' }
    }

    const expiryBadInput = options?.expiryBadInput ?? false
    const nowMs = options?.now?.() ?? Date.now()
    const expiryValidation = validateTenantExpiryInput(rawValues.expires_at, nowMs, { badInput: expiryBadInput })
    if (!expiryValidation.ok) {
      errors.expires_at = { type: 'validate', message: expiryValidation.error }
    }

    const mode = rawValues.initial_admin.mode
    let initialAdminCandidate: CreateTenantRequest['initial_admin']

    if (mode === 'existing') {
      const accountId = rawValues.initial_admin.account_id.trim()
      if (accountId.length === 0) {
        initialAdminErrors.account_id = {
          type: 'required',
          message: '请搜索并选择一个已有平台账号作为初始租户管理员',
        }
      }
      initialAdminCandidate = {
        mode: 'existing',
        account_id: accountId,
      }
    } else {
      const username = rawValues.initial_admin.username.trim()
      const displayName = rawValues.initial_admin.display_name.trim()
      const email = rawValues.initial_admin.email.trim()

      if (username.length === 0) {
        initialAdminErrors.username = { type: 'required', message: '请输入初始管理员用户名' }
      } else if (!USERNAME_PATTERN.test(username)) {
        initialAdminErrors.username = {
          type: 'validate',
          message: '用户名须为 3–32 位，仅限字母、数字、下划线（_）、点（.）或连字符（-）',
        }
      }

      if (rawValues.initial_admin.display_name.includes('\u0000')) {
        initialAdminErrors.display_name = { type: 'validate', message: '姓名不能包含非法空字符' }
      } else if (displayName.length === 0) {
        initialAdminErrors.display_name = { type: 'required', message: '请输入初始管理员姓名' }
      } else if (displayName.length > MAX_DISPLAY_NAME_LENGTH) {
        initialAdminErrors.display_name = {
          type: 'too_big',
          message: `姓名长度不能超过 ${formatNumber(MAX_DISPLAY_NAME_LENGTH)} 个字符`,
        }
      }

      if (email.length === 0) {
        initialAdminErrors.email = { type: 'required', message: '请输入初始管理员邮箱' }
      } else if (email.length > MAX_EMAIL_LENGTH || !EMAIL_BASIC_PATTERN.test(email)) {
        initialAdminErrors.email = { type: 'validate', message: '请输入合法的邮箱地址' }
      }

      initialAdminCandidate = {
        mode: 'new',
        username,
        display_name: displayName,
        email,
      }
    }

    const zodResult = CreateTenantBody.safeParse({
      code,
      name: trimmedName,
      plan_id: rawValues.plan_id.trim(),
      expires_at: expiryValidation.ok ? expiryValidation.iso : null,
      initial_admin: initialAdminCandidate,
    })

    if (!zodResult.success) {
      for (const issue of zodResult.error.issues) {
        const [first, second] = issue.path

        if (first === 'code' && errors.code === undefined) {
          errors.code = {
            type: issue.code,
            message: `租户编码须为 ${formatNumber(createTenantBodyCodeMin)}–${formatNumber(createTenantBodyCodeMax)} 位小写字母、数字或下划线，且以小写字母开头`,
          }
          continue
        }

        if (first === 'name' && errors.name === undefined) {
          errors.name = {
            type: issue.code,
            message:
              issue.code === 'too_big'
                ? `租户名称长度不能超过 ${formatNumber(createTenantBodyNameMax)} 个字符`
                : '请输入租户名称',
          }
          continue
        }

        if (first === 'plan_id' && errors.plan_id === undefined) {
          errors.plan_id = {
            type: issue.code,
            message: '请选择有效的启用中功能套餐',
          }
          continue
        }

        if (first === 'expires_at' && errors.expires_at === undefined) {
          errors.expires_at = {
            type: issue.code,
            message: '请输入合法的带时区到期时间',
          }
          continue
        }

        if (first === 'initial_admin') {
          if (second === 'account_id' && initialAdminErrors.account_id === undefined) {
            initialAdminErrors.account_id = {
              type: issue.code,
              message: '请选择有效的已有平台账号',
            }
          } else if (second === 'username' && initialAdminErrors.username === undefined) {
            initialAdminErrors.username = {
              type: issue.code,
              message: '请输入合法的初始管理员用户名',
            }
          } else if (second === 'display_name' && initialAdminErrors.display_name === undefined) {
            initialAdminErrors.display_name = {
              type: issue.code,
              message: '请输入初始管理员姓名',
            }
          } else if (second === 'email' && initialAdminErrors.email === undefined) {
            initialAdminErrors.email = {
              type: issue.code,
              message: '请输入合法的邮箱地址',
            }
          }
        }
      }
    }

    if (Object.keys(initialAdminErrors).length > 0) {
      errors.initial_admin = initialAdminErrors
    }

    if (Object.keys(errors).length > 0) {
      return { values: {}, errors }
    }

    return {
      values: {
        code,
        name: trimmedName,
        plan_id: rawValues.plan_id.trim(),
        expires_at: rawValues.expires_at,
        initial_admin: {
          ...rawValues.initial_admin,
          account_id: rawValues.initial_admin.account_id.trim(),
          username: rawValues.initial_admin.username.trim(),
          display_name: rawValues.initial_admin.display_name.trim(),
          email: rawValues.initial_admin.email.trim(),
        },
      },
      errors: {},
    }
  }
}

export type BuildCreateTenantPayloadResult =
  | {
      ok: true
      payload: CreateTenantRequest
    }
  | {
      ok: false
      expiryError: string
    }

export function buildCreateTenantPayload(
  values: CreateTenantFormValues,
  nowMs: number = Date.now(),
  options?: { badInput?: boolean },
): BuildCreateTenantPayloadResult {
  const expiryResult = validateTenantExpiryInput(values.expires_at, nowMs, { badInput: options?.badInput })
  if (!expiryResult.ok) {
    return {
      ok: false,
      expiryError: expiryResult.error,
    }
  }

  return {
    ok: true,
    payload: {
      code: values.code,
      name: values.name.trim(),
      plan_id: values.plan_id.trim(),
      expires_at: expiryResult.iso,
      initial_admin:
        values.initial_admin.mode === 'existing'
          ? {
              mode: 'existing',
              account_id: values.initial_admin.account_id.trim(),
            }
          : {
              mode: 'new',
              username: values.initial_admin.username.trim(),
              display_name: values.initial_admin.display_name.trim(),
              email: values.initial_admin.email.trim(),
            },
    },
  }
}

function resolveCreateTenantServerFieldPath(
  loc: readonly (string | number)[],
): FieldPath<CreateTenantFormValues> | null {
  const segments = loc[0] === 'body' ? loc.slice(1) : loc
  const [first, second, third] = segments

  if (first === 'code') {
    return 'code'
  }
  if (first === 'name') {
    return 'name'
  }
  if (first === 'plan_id') {
    return 'plan_id'
  }
  if (first === 'expires_at') {
    return 'expires_at'
  }
  if (first === 'initial_admin') {
    // 兼容 ['body', 'initial_admin', 'username'] 与 Pydantic 联合判别式 ['body', 'initial_admin', 'new', 'username']
    const leaf = second === 'existing' || second === 'new' ? third : second
    if (leaf === 'account_id') {
      return 'initial_admin.account_id'
    }
    if (leaf === 'username') {
      return 'initial_admin.username'
    }
    if (leaf === 'display_name') {
      return 'initial_admin.display_name'
    }
    if (leaf === 'email') {
      return 'initial_admin.email'
    }
  }

  return null
}

export function applyCreateTenantServerValidationErrors(
  detail: ErrorResponseDetail | undefined,
  setError: UseFormSetError<CreateTenantFormValues>,
): { appliedCount: number; unmatchedMessages: string[] } {
  const parsed = validationDetailSchema.safeParse(detail)
  if (!parsed.success) {
    return { appliedCount: 0, unmatchedMessages: [] }
  }

  const grouped = new Map<FieldPath<CreateTenantFormValues>, string[]>()
  const unmatchedMessages: string[] = []

  for (const item of parsed.data.fields) {
    const fieldPath = resolveCreateTenantServerFieldPath(item.loc)
    if (fieldPath !== null) {
      const existing = grouped.get(fieldPath)
      if (existing) {
        existing.push(item.message)
      } else {
        grouped.set(fieldPath, [item.message])
      }
    } else {
      unmatchedMessages.push(item.message)
    }
  }

  let appliedCount = 0
  for (const [fieldPath, messages] of grouped.entries()) {
    setError(fieldPath, {
      type: 'server',
      message: messages.join('；'),
    })
    appliedCount += 1
  }

  return { appliedCount, unmatchedMessages }
}
