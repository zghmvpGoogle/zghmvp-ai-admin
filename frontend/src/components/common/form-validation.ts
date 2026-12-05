import type { FieldPath, FieldValues, UseFormSetError } from 'react-hook-form'
import { z } from 'zod'

import { ErrorCode, type ErrorResponseDetail } from '@/api/generated/model'
import { ApiError } from '@/lib/api-client'

const validationFieldItemSchema = z.object({
  loc: z.array(z.union([z.string(), z.number()])),
  code: z.string().optional(),
  message: z.string().min(1),
})

const validationDetailSchema = z.object({
  fields: z.array(validationFieldItemSchema),
})

const LOCATION_PREFIXES = new Set<string>(['body', 'query', 'path', 'header'])
const DISCRIMINATOR_TAGS = new Set<string>(['existing', 'new'])

export interface NormalizedValidationFieldError {
  rawLoc: readonly (string | number)[]
  candidates: readonly string[]
  message: string
}

export interface ApplyServerValidationErrorsOptions<TFieldValues extends FieldValues> {
  allowedFields?: readonly (FieldPath<TFieldValues> & string)[]
  fieldMap?: Readonly<Record<string, FieldPath<TFieldValues> & string>>
}

export interface ApplyServerValidationErrorsResult {
  isValidationError: boolean
  appliedCount: number
  unmatchedMessages: string[]
}

function buildFieldPathCandidates(rawLoc: readonly (string | number)[]): string[] {
  const trimmed =
    rawLoc.length > 1 && typeof rawLoc[0] === 'string' && LOCATION_PREFIXES.has(rawLoc[0]) ? rawLoc.slice(1) : rawLoc

  if (trimmed.length === 0) {
    return []
  }

  const candidates: string[] = []
  const pushUnique = (candidate: string) => {
    if (candidate.length > 0 && !candidates.includes(candidate)) {
      candidates.push(candidate)
    }
  }

  // 1. 完整点号路径（如 ["account", "login"] -> "account.login"，["part_time_department_ids", 0] -> "part_time_department_ids.0"）
  pushUnique(trimmed.map(String).join('.'))

  // 2. 兼容 Pydantic 联合判别式路径（如 ["account", "existing", "login"] -> "account.login"）
  if (trimmed.length >= 3 && typeof trimmed[1] === 'string' && DISCRIMINATOR_TAGS.has(trimmed[1])) {
    const withoutTag = [trimmed[0], ...trimmed.slice(2)]
    pushUnique(withoutTag.map(String).join('.'))
  }

  // 3. 若末尾为数组下标（如 ["part_time_department_ids", 0] 或 ["data_scope", "department_ids", 0]），回退到数组字段本身
  if (typeof trimmed.at(-1) === 'number' && trimmed.length >= 2) {
    pushUnique(trimmed.slice(0, -1).map(String).join('.'))
  }

  // 4. 逐级向父字段回退（如 ["data_scope", "department_ids"] 在表单中扁平或归组时仍可命中父级）
  if (trimmed.length >= 2 && typeof trimmed[0] === 'string') {
    pushUnique(trimmed[0])
  }

  return candidates
}

export function parseValidationDetail(errorOrDetail: unknown): {
  isValidationError: boolean
  items: NormalizedValidationFieldError[]
} {
  let detail: ErrorResponseDetail | null | undefined
  if (errorOrDetail instanceof ApiError) {
    if (errorOrDetail.code !== ErrorCode.VALIDATION_FAILED) {
      return { isValidationError: false, items: [] }
    }
    detail = errorOrDetail.detail
  } else if (typeof errorOrDetail === 'object' && errorOrDetail !== null) {
    detail = errorOrDetail as ErrorResponseDetail
  } else {
    return { isValidationError: false, items: [] }
  }

  const parsed = validationDetailSchema.safeParse(detail)
  if (!parsed.success) {
    return { isValidationError: errorOrDetail instanceof ApiError, items: [] }
  }

  return {
    isValidationError: true,
    items: parsed.data.fields.map((field) => ({
      rawLoc: field.loc,
      candidates: buildFieldPathCandidates(field.loc),
      message: field.message,
    })),
  }
}

/**
 * 统一将后端 VALIDATION_FAILED 的 detail.fields 映射到 react-hook-form 对应字段。
 */
export function applyServerValidationErrors<TFieldValues extends FieldValues>(
  errorOrDetail: unknown,
  setError: UseFormSetError<TFieldValues>,
  options?: ApplyServerValidationErrorsOptions<TFieldValues>,
): ApplyServerValidationErrorsResult {
  const { isValidationError, items } = parseValidationDetail(errorOrDetail)
  if (!isValidationError || items.length === 0) {
    return {
      isValidationError,
      appliedCount: 0,
      unmatchedMessages: [],
    }
  }

  const allowedSet = options?.allowedFields ? new Set<string>(options.allowedFields) : null
  const fieldMap = options?.fieldMap
  const grouped = new Map<FieldPath<TFieldValues>, string[]>()
  const unmatchedMessages: string[] = []

  for (const item of items) {
    let resolvedField: (FieldPath<TFieldValues> & string) | null = null

    for (const candidate of item.candidates) {
      const mapped = fieldMap?.[candidate]
      if (mapped !== undefined) {
        if (allowedSet === null || allowedSet.has(mapped)) {
          resolvedField = mapped
          break
        }
      }
      if (allowedSet === null || allowedSet.has(candidate)) {
        resolvedField = candidate as FieldPath<TFieldValues> & string
        break
      }
    }

    if (resolvedField !== null) {
      const existing = grouped.get(resolvedField)
      if (existing) {
        if (!existing.includes(item.message)) {
          existing.push(item.message)
        }
      } else {
        grouped.set(resolvedField, [item.message])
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

  return {
    isValidationError: true,
    appliedCount,
    unmatchedMessages,
  }
}
