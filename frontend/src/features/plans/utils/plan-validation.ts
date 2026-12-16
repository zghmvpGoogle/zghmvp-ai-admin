import type { FieldError, FieldErrors, FieldPath, Resolver, ResolverResult, UseFormSetError } from 'react-hook-form'
import { z } from 'zod'

import type {
  CreatePlanRequest,
  ErrorResponseDetail,
  PlanDetailResponse,
  UpdatePlanRequest,
} from '@/api/generated/model'
import { CreatePlanBody, createPlanBodyNameMax, UpdatePlanBody } from '@/api/generated/zod/plans/plans.zod'
import { PLAN_QUOTA_FIELD_SPECS, PLAN_QUOTA_SPEC_MAP, type PlanQuotaFieldKey } from '@/features/plans/constants'
import { formatNumber } from '@/lib/format'

export interface PlanQuotasFormValues {
  max_users: string
  storage_quota_gb: string
  max_concurrent_tasks: string
  ai_monthly_token_quota: string
  ai_requests_per_user_per_minute: string
  max_analysis_projects: string
  max_analysis_concurrent_runs: string
  max_analysis_schedules: string
  max_analysis_share_links: string
  analysis_history_retention_days: string
}

export interface PlanFormValues {
  code: string
  name: string
  permission_codes: string[]
  quotas: PlanQuotasFormValues
}

export type PlanFormMode = 'create' | 'edit'

const INTEGER_PATTERN = /^-?\d+$/

const validationFieldItemSchema = z.object({
  loc: z.array(z.union([z.string(), z.number()])),
  code: z.string().optional(),
  message: z.string().min(1),
})

const validationDetailSchema = z.object({
  fields: z.array(validationFieldItemSchema),
})

const QUOTA_KEYS = new Set<string>(PLAN_QUOTA_FIELD_SPECS.map((spec) => spec.key))

export function buildDefaultPlanFormValues(): PlanFormValues {
  return {
    code: '',
    name: '',
    permission_codes: [],
    quotas: {
      max_users: String(PLAN_QUOTA_SPEC_MAP.max_users.defaultValue),
      storage_quota_gb: String(PLAN_QUOTA_SPEC_MAP.storage_quota_gb.defaultValue),
      max_concurrent_tasks: String(PLAN_QUOTA_SPEC_MAP.max_concurrent_tasks.defaultValue),
      ai_monthly_token_quota: String(PLAN_QUOTA_SPEC_MAP.ai_monthly_token_quota.defaultValue),
      ai_requests_per_user_per_minute: String(PLAN_QUOTA_SPEC_MAP.ai_requests_per_user_per_minute.defaultValue),
      max_analysis_projects: String(PLAN_QUOTA_SPEC_MAP.max_analysis_projects.defaultValue),
      max_analysis_concurrent_runs: String(PLAN_QUOTA_SPEC_MAP.max_analysis_concurrent_runs.defaultValue),
      max_analysis_schedules: String(PLAN_QUOTA_SPEC_MAP.max_analysis_schedules.defaultValue),
      max_analysis_share_links: String(PLAN_QUOTA_SPEC_MAP.max_analysis_share_links.defaultValue),
      analysis_history_retention_days: String(PLAN_QUOTA_SPEC_MAP.analysis_history_retention_days.defaultValue),
    },
  }
}

export function buildPlanFormValuesFromDetail(detail: PlanDetailResponse): PlanFormValues {
  return {
    code: detail.code,
    name: detail.name,
    permission_codes: [...detail.permission_codes],
    quotas: {
      max_users: String(detail.quotas.max_users),
      storage_quota_gb: String(detail.quotas.storage_quota_gb),
      max_concurrent_tasks: String(detail.quotas.max_concurrent_tasks),
      ai_monthly_token_quota: String(detail.quotas.ai_monthly_token_quota),
      ai_requests_per_user_per_minute: String(detail.quotas.ai_requests_per_user_per_minute),
      max_analysis_projects: String(detail.quotas.max_analysis_projects),
      max_analysis_concurrent_runs: String(detail.quotas.max_analysis_concurrent_runs),
      max_analysis_schedules: String(detail.quotas.max_analysis_schedules),
      max_analysis_share_links: String(detail.quotas.max_analysis_share_links),
      analysis_history_retention_days: String(detail.quotas.analysis_history_retention_days),
    },
  }
}

function parseStrictIntegerInput(raw: string): number | null {
  const trimmed = raw.trim()
  if (trimmed === '' || !INTEGER_PATTERN.test(trimmed)) {
    return null
  }
  const parsed = Number(trimmed)
  if (!Number.isSafeInteger(parsed)) {
    return null
  }
  return parsed
}

function buildQuotaRangeMessage(key: PlanQuotaFieldKey): string {
  const spec = PLAN_QUOTA_SPEC_MAP[key]
  return `${spec.label}须为 ${formatNumber(spec.min)} 至 ${formatNumber(spec.max)} 之间的整数`
}

export function createPlanFormResolver(mode: PlanFormMode): Resolver<PlanFormValues> {
  return (rawValues): ResolverResult<PlanFormValues> => {
    const errors: FieldErrors<PlanFormValues> = {}
    const quotaErrors: Partial<Record<PlanQuotaFieldKey, FieldError>> = {}

    const trimmedName = rawValues.name.trim()
    if (rawValues.name.includes('\u0000')) {
      errors.name = { type: 'validate', message: '套餐名称不能包含非法空字符' }
    } else if (trimmedName.length === 0) {
      errors.name = { type: 'too_small', message: '请输入套餐名称' }
    }

    if (mode === 'create' && rawValues.code.length === 0) {
      errors.code = { type: 'too_small', message: '请输入套餐编码' }
    }

    const parsedQuotas: Partial<Record<PlanQuotaFieldKey, number>> = {}
    for (const spec of PLAN_QUOTA_FIELD_SPECS) {
      const rawQuota = rawValues.quotas[spec.key]
      if (rawQuota.trim() === '') {
        quotaErrors[spec.key] = { type: 'required', message: `请输入${spec.label}` }
        continue
      }
      const parsed = parseStrictIntegerInput(rawQuota)
      if (parsed === null) {
        quotaErrors[spec.key] = { type: 'invalid_type', message: `${spec.label}须为有效整数` }
        continue
      }
      parsedQuotas[spec.key] = parsed
    }

    const quotasCandidate = {
      max_users: parsedQuotas.max_users ?? PLAN_QUOTA_SPEC_MAP.max_users.defaultValue,
      storage_quota_gb: parsedQuotas.storage_quota_gb ?? PLAN_QUOTA_SPEC_MAP.storage_quota_gb.defaultValue,
      max_concurrent_tasks: parsedQuotas.max_concurrent_tasks ?? PLAN_QUOTA_SPEC_MAP.max_concurrent_tasks.defaultValue,
      ai_monthly_token_quota:
        parsedQuotas.ai_monthly_token_quota ?? PLAN_QUOTA_SPEC_MAP.ai_monthly_token_quota.defaultValue,
      ai_requests_per_user_per_minute:
        parsedQuotas.ai_requests_per_user_per_minute ??
        PLAN_QUOTA_SPEC_MAP.ai_requests_per_user_per_minute.defaultValue,
      max_analysis_projects:
        parsedQuotas.max_analysis_projects ?? PLAN_QUOTA_SPEC_MAP.max_analysis_projects.defaultValue,
      max_analysis_concurrent_runs:
        parsedQuotas.max_analysis_concurrent_runs ?? PLAN_QUOTA_SPEC_MAP.max_analysis_concurrent_runs.defaultValue,
      max_analysis_schedules:
        parsedQuotas.max_analysis_schedules ?? PLAN_QUOTA_SPEC_MAP.max_analysis_schedules.defaultValue,
      max_analysis_share_links:
        parsedQuotas.max_analysis_share_links ?? PLAN_QUOTA_SPEC_MAP.max_analysis_share_links.defaultValue,
      analysis_history_retention_days:
        parsedQuotas.analysis_history_retention_days ??
        PLAN_QUOTA_SPEC_MAP.analysis_history_retention_days.defaultValue,
    }

    const zodResult =
      mode === 'create'
        ? CreatePlanBody.safeParse({
            code: rawValues.code,
            name: trimmedName,
            permission_codes: rawValues.permission_codes,
            quotas: quotasCandidate,
          })
        : UpdatePlanBody.safeParse({
            name: trimmedName,
            permission_codes: rawValues.permission_codes,
            quotas: quotasCandidate,
            version: 1,
          })

    if (!zodResult.success) {
      for (const issue of zodResult.error.issues) {
        const [first, second] = issue.path

        if (first === 'code' && mode === 'create' && errors.code === undefined) {
          errors.code = {
            type: issue.code,
            message: '套餐编码须为 2–32 位小写字母、数字或下划线，且以小写字母开头',
          }
          continue
        }

        if (first === 'name' && errors.name === undefined) {
          errors.name = {
            type: issue.code,
            message:
              issue.code === 'too_big'
                ? `套餐名称长度不能超过 ${formatNumber(createPlanBodyNameMax)} 个字符`
                : '请输入套餐名称',
          }
          continue
        }

        if (first === 'permission_codes' && errors.permission_codes === undefined) {
          errors.permission_codes = {
            type: issue.code,
            message: '功能权限码格式无效，请重新选择',
          }
          continue
        }

        if (first === 'quotas' && typeof second === 'string' && QUOTA_KEYS.has(second)) {
          const quotaKey = second as PlanQuotaFieldKey
          if (quotaErrors[quotaKey] === undefined) {
            quotaErrors[quotaKey] = {
              type: issue.code,
              message: buildQuotaRangeMessage(quotaKey),
            }
          }
        }
      }
    }

    if (Object.keys(quotaErrors).length > 0) {
      errors.quotas = quotaErrors
    }

    if (Object.keys(errors).length > 0) {
      return { values: {}, errors }
    }

    return {
      values: {
        code: rawValues.code,
        name: trimmedName,
        permission_codes: [...rawValues.permission_codes],
        quotas: { ...rawValues.quotas },
      },
      errors: {},
    }
  }
}

export function buildCreatePlanPayload(values: PlanFormValues): CreatePlanRequest {
  return {
    code: values.code,
    name: values.name.trim(),
    permission_codes: [...values.permission_codes],
    quotas: {
      max_users: Number(values.quotas.max_users.trim()),
      storage_quota_gb: Number(values.quotas.storage_quota_gb.trim()),
      max_concurrent_tasks: Number(values.quotas.max_concurrent_tasks.trim()),
      ai_monthly_token_quota: Number(values.quotas.ai_monthly_token_quota.trim()),
      ai_requests_per_user_per_minute: Number(values.quotas.ai_requests_per_user_per_minute.trim()),
      max_analysis_projects: Number(values.quotas.max_analysis_projects.trim()),
      max_analysis_concurrent_runs: Number(values.quotas.max_analysis_concurrent_runs.trim()),
      max_analysis_schedules: Number(values.quotas.max_analysis_schedules.trim()),
      max_analysis_share_links: Number(values.quotas.max_analysis_share_links.trim()),
      analysis_history_retention_days: Number(values.quotas.analysis_history_retention_days.trim()),
    },
  }
}

export function buildUpdatePlanPayload(values: PlanFormValues, version: number): UpdatePlanRequest {
  return {
    name: values.name.trim(),
    permission_codes: [...values.permission_codes],
    quotas: {
      max_users: Number(values.quotas.max_users.trim()),
      storage_quota_gb: Number(values.quotas.storage_quota_gb.trim()),
      max_concurrent_tasks: Number(values.quotas.max_concurrent_tasks.trim()),
      ai_monthly_token_quota: Number(values.quotas.ai_monthly_token_quota.trim()),
      ai_requests_per_user_per_minute: Number(values.quotas.ai_requests_per_user_per_minute.trim()),
      max_analysis_projects: Number(values.quotas.max_analysis_projects.trim()),
      max_analysis_concurrent_runs: Number(values.quotas.max_analysis_concurrent_runs.trim()),
      max_analysis_schedules: Number(values.quotas.max_analysis_schedules.trim()),
      max_analysis_share_links: Number(values.quotas.max_analysis_share_links.trim()),
      analysis_history_retention_days: Number(values.quotas.analysis_history_retention_days.trim()),
    },
    version,
  }
}

function resolveServerFieldPath(loc: readonly (string | number)[]): FieldPath<PlanFormValues> | null {
  const segments = loc[0] === 'body' ? loc.slice(1) : loc
  const [first, second] = segments

  if (first === 'code') {
    return 'code'
  }
  if (first === 'name') {
    return 'name'
  }
  if (first === 'permission_codes') {
    return 'permission_codes'
  }
  if (first === 'quotas' && typeof second === 'string' && QUOTA_KEYS.has(second)) {
    return `quotas.${second as PlanQuotaFieldKey}`
  }

  return null
}

export function applyPlanServerValidationErrors(
  detail: ErrorResponseDetail | undefined,
  setError: UseFormSetError<PlanFormValues>,
): { appliedCount: number; unmatchedMessages: string[] } {
  const parsed = validationDetailSchema.safeParse(detail)
  if (!parsed.success) {
    return { appliedCount: 0, unmatchedMessages: [] }
  }

  const grouped = new Map<FieldPath<PlanFormValues>, string[]>()
  const unmatchedMessages: string[] = []

  for (const item of parsed.data.fields) {
    const fieldPath = resolveServerFieldPath(item.loc)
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
