import { z } from 'zod'

import {
  ConfigValueType,
  ErrorCode,
  StricterDirection,
  type ConfigUnit,
  type ConfigValue,
  type PlatformSettingItem,
  type TenantSettingItem,
} from '@/api/generated/model'
import { CONFIG_UNIT_LABELS, SETTINGS_FIELD_ERROR_CODE_MESSAGES } from '@/features/settings/constants'
import { ApiError } from '@/lib/api-client'
import { formatNumber } from '@/lib/format'

export type SettingMetadataItem = PlatformSettingItem | TenantSettingItem

export function formatUnitSuffix(unit: ConfigUnit | null | undefined): string {
  if (!unit) {
    return ''
  }
  const label = CONFIG_UNIT_LABELS[unit]
  return label ? ` ${label}` : ''
}

export function formatSettingValueDisplay(
  value: ConfigValue | null | undefined,
  valueType: ConfigValueType,
  unit?: ConfigUnit | null,
): string {
  if (value === null || value === undefined) {
    return '未设置'
  }
  if (valueType === ConfigValueType.bool) {
    return value === true ? '开启' : '关闭'
  }
  if (valueType === ConfigValueType.int && typeof value === 'number') {
    return `${formatNumber(value)}${formatUnitSuffix(unit)}`
  }
  return String(value)
}

export function isTenantSettingItem(item: SettingMetadataItem): item is TenantSettingItem {
  return 'platform_value' in item
}

/**
 * 按单条配置项元数据动态生成 Zod 校验器，不写死任何配置键。
 * 前后端保持同口径：类型、数值/长度范围、租户单向收紧方向。
 */
export function validateSettingDraftValue(
  item: SettingMetadataItem,
  rawValue: string | boolean,
  mode: 'platform' | 'tenant',
): { ok: true; parsedValue: ConfigValue } | { ok: false; message: string } {
  const unitSuffix = formatUnitSuffix(item.unit)

  if (item.value_type === ConfigValueType.bool) {
    const boolSchema = z.boolean({ error: '请选择开启或关闭' })
    const parsed = boolSchema.safeParse(rawValue)
    if (!parsed.success) {
      return { ok: false, message: parsed.error.issues[0]?.message ?? '请选择开启或关闭' }
    }
    if (
      mode === 'tenant' &&
      isTenantSettingItem(item) &&
      item.stricter_direction === StricterDirection.higher &&
      item.platform_value === true &&
      !parsed.data
    ) {
      return { ok: false, message: '仅可调严：平台已强制开启，本租户不可关闭' }
    }
    return { ok: true, parsedValue: parsed.data }
  }

  if (item.value_type === ConfigValueType.int) {
    const text = typeof rawValue === 'string' ? rawValue.trim() : ''
    if (text.length === 0) {
      return { ok: false, message: '请输入整数' }
    }
    if (!/^-?\d+$/.test(text)) {
      return { ok: false, message: '请输入合法整数' }
    }
    const numericValue = Number(text)
    if (!Number.isSafeInteger(numericValue)) {
      return { ok: false, message: '整数超出可表示范围' }
    }

    let numberSchema = z.number().int('请输入合法整数')
    if (item.minimum !== null && item.minimum !== undefined) {
      numberSchema = numberSchema.min(item.minimum, `不得小于 ${formatNumber(item.minimum)}${unitSuffix}`)
    }
    if (item.maximum !== null && item.maximum !== undefined) {
      numberSchema = numberSchema.max(item.maximum, `不得大于 ${formatNumber(item.maximum)}${unitSuffix}`)
    }

    const baseCheck = numberSchema.safeParse(numericValue)
    if (!baseCheck.success) {
      return { ok: false, message: baseCheck.error.issues[0]?.message ?? '配置值超出允许范围' }
    }

    if (mode === 'tenant' && isTenantSettingItem(item) && typeof item.platform_value === 'number') {
      if (item.stricter_direction === StricterDirection.lower && numericValue > item.platform_value) {
        return {
          ok: false,
          message: `仅可调严：不得大于平台值 ${formatNumber(item.platform_value)}${unitSuffix}`,
        }
      }
      if (item.stricter_direction === StricterDirection.higher && numericValue < item.platform_value) {
        return {
          ok: false,
          message: `仅可调严：不得小于平台值 ${formatNumber(item.platform_value)}${unitSuffix}`,
        }
      }
    }

    return { ok: true, parsedValue: numericValue }
  }

  if (item.value_type === ConfigValueType.secret) {
    const text = typeof rawValue === 'string' ? rawValue.trim() : ''
    let secretSchema = z.string().min(1, '请输入新的敏感配置值')
    const minLen = item.minimum ?? 12
    const maxLen = item.maximum ?? 512
    secretSchema = secretSchema
      .min(minLen, `长度至少为 ${formatNumber(minLen)} 个字符`)
      .max(maxLen, `长度不能超过 ${formatNumber(maxLen)} 个字符`)

    const parsed = secretSchema.safeParse(text)
    if (!parsed.success) {
      return { ok: false, message: parsed.error.issues[0]?.message ?? '敏感配置值格式不符合要求' }
    }
    return { ok: true, parsedValue: parsed.data }
  }

  // str 类型
  const text = typeof rawValue === 'string' ? rawValue.trim() : ''
  let stringSchema = z.string()
  if (item.minimum !== null && item.minimum !== undefined) {
    stringSchema = stringSchema.min(item.minimum, `长度至少为 ${formatNumber(item.minimum)} 个字符`)
  }
  if (item.maximum !== null && item.maximum !== undefined) {
    stringSchema = stringSchema.max(item.maximum, `长度不能超过 ${formatNumber(item.maximum)} 个字符`)
  }
  const parsed = stringSchema.safeParse(text)
  if (!parsed.success) {
    return { ok: false, message: parsed.error.issues[0]?.message ?? '配置值格式不符合要求' }
  }
  return { ok: true, parsedValue: parsed.data }
}

const serverValidationFieldSchema = z.object({
  loc: z.array(z.union([z.string(), z.number()])),
  code: z.string().optional(),
  message: z.string().min(1),
})

const serverValidationDetailSchema = z.object({
  fields: z.array(serverValidationFieldSchema),
})

export interface MappedSettingsValidationError {
  fieldErrors: Record<string, string>
  unmatchedMessages: string[]
}

function resolveSettingsFieldMessage(code: string | undefined, serverMessage: string): string {
  const trimmed = serverMessage.trim()
  if (trimmed.length > 0) {
    if (code === 'config_not_stricter' && !trimmed.includes('仅可调严')) {
      return `仅可调严：${trimmed}`
    }
    return trimmed
  }
  if (code !== undefined) {
    const mapped = SETTINGS_FIELD_ERROR_CODE_MESSAGES[code]
    if (mapped !== undefined) {
      return mapped
    }
  }
  return '参数校验未通过，请检查输入'
}

/**
 * 将后端 VALIDATION_FAILED 的 detail.fields 按 loc 中的 changes 序号映射回对应配置项 key。
 */
export function mapSettingsServerValidationErrors(
  error: unknown,
  submittedChanges: readonly { key: string }[],
): MappedSettingsValidationError | null {
  if (!(error instanceof ApiError) || error.code !== ErrorCode.VALIDATION_FAILED) {
    return null
  }

  const parsed = serverValidationDetailSchema.safeParse(error.detail)
  if (!parsed.success) {
    return {
      fieldErrors: {},
      unmatchedMessages: [error.response.message || '参数校验未通过，请检查输入'],
    }
  }

  const fieldMessages = new Map<string, string[]>()
  const unmatchedMessages: string[] = []

  for (const field of parsed.data.fields) {
    const resolvedMessage = resolveSettingsFieldMessage(field.code, field.message)
    const changesIdx = field.loc.indexOf('changes')
    const rawChangeIndex = changesIdx >= 0 ? field.loc[changesIdx + 1] : undefined
    const targetChange =
      typeof rawChangeIndex === 'number' && rawChangeIndex >= 0 && rawChangeIndex < submittedChanges.length
        ? submittedChanges[rawChangeIndex]
        : undefined

    if (targetChange !== undefined) {
      const existing = fieldMessages.get(targetChange.key) ?? []
      if (!existing.includes(resolvedMessage)) {
        existing.push(resolvedMessage)
      }
      fieldMessages.set(targetChange.key, existing)
    } else if (!unmatchedMessages.includes(resolvedMessage)) {
      unmatchedMessages.push(resolvedMessage)
    }
  }

  const fieldErrors: Record<string, string> = {}
  for (const [key, messages] of fieldMessages.entries()) {
    fieldErrors[key] = messages.join('；')
  }

  return { fieldErrors, unmatchedMessages }
}
