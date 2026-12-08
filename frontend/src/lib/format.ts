export const DEFAULT_LOCALE = 'zh-CN'
export const DEFAULT_TIME_ZONE = 'Asia/Shanghai'
export const EMPTY_DISPLAY = '—'

export interface FormatDateOptions {
  emptyText?: string
  timeZone?: string
}

export interface FormatNumberOptions extends Intl.NumberFormatOptions {
  emptyText?: string
}

function toValidDate(value: string | number | Date | null | undefined): Date | null {
  if (value === null || value === undefined || value === '') {
    return null
  }
  const date = value instanceof Date ? value : new Date(value)
  return Number.isNaN(date.getTime()) ? null : date
}

function formatDateParts(date: Date, timeZone: string, mode: 'date' | 'datetime' | 'minute'): string {
  const includeTime = mode !== 'date'
  const includeSeconds = mode === 'datetime'
  const formatter = new Intl.DateTimeFormat(DEFAULT_LOCALE, {
    timeZone,
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    ...(includeTime
      ? {
          hour: '2-digit',
          minute: '2-digit',
          ...(includeSeconds ? { second: '2-digit' } : {}),
          hourCycle: 'h23',
        }
      : {}),
  })

  const parts = new Map<Intl.DateTimeFormatPartTypes, string>()
  for (const part of formatter.formatToParts(date)) {
    parts.set(part.type, part.value)
  }

  const year = (parts.get('year') ?? '').padStart(4, '0')
  const month = parts.get('month') ?? ''
  const day = parts.get('day') ?? ''
  const dateText = `${year}-${month}-${day}`

  if (!includeTime) {
    return dateText
  }

  const hour = parts.get('hour') ?? '00'
  const minute = parts.get('minute') ?? '00'
  if (!includeSeconds) {
    return `${dateText} ${hour}:${minute}`
  }

  const second = parts.get('second') ?? '00'
  return `${dateText} ${hour}:${minute}:${second}`
}

export function formatDateTime(value: string | number | Date | null | undefined, options?: FormatDateOptions): string {
  const emptyText = options?.emptyText ?? EMPTY_DISPLAY
  const date = toValidDate(value)
  if (date === null) {
    return emptyText
  }

  return formatDateParts(date, options?.timeZone ?? DEFAULT_TIME_ZONE, 'datetime')
}

export function formatDateTimeMinute(
  value: string | number | Date | null | undefined,
  options?: FormatDateOptions,
): string {
  const emptyText = options?.emptyText ?? EMPTY_DISPLAY
  const date = toValidDate(value)
  if (date === null) {
    return emptyText
  }

  return formatDateParts(date, options?.timeZone ?? DEFAULT_TIME_ZONE, 'minute')
}

export function formatDate(value: string | number | Date | null | undefined, options?: FormatDateOptions): string {
  const emptyText = options?.emptyText ?? EMPTY_DISPLAY
  const date = toValidDate(value)
  if (date === null) {
    return emptyText
  }

  return formatDateParts(date, options?.timeZone ?? DEFAULT_TIME_ZONE, 'date')
}

export function formatNumber(value: number | null | undefined, options?: FormatNumberOptions): string {
  const { emptyText = EMPTY_DISPLAY, ...intlOptions } = options ?? {}
  if (value === null || value === undefined || Number.isNaN(value)) {
    return emptyText
  }

  return new Intl.NumberFormat(DEFAULT_LOCALE, intlOptions).format(value)
}

export function formatPercent(
  value: number | null | undefined,
  options?: { minimumFractionDigits?: number; maximumFractionDigits?: number; emptyText?: string },
): string {
  return formatNumber(value, {
    style: 'percent',
    minimumFractionDigits: options?.minimumFractionDigits ?? 0,
    maximumFractionDigits: options?.maximumFractionDigits ?? 2,
    emptyText: options?.emptyText,
  })
}

const BYTE_UNITS = ['B', 'KB', 'MB', 'GB', 'TB'] as const

export function formatBytes(value: number | null | undefined, options?: { emptyText?: string }): string {
  const emptyText = options?.emptyText ?? EMPTY_DISPLAY
  if (value === null || value === undefined || Number.isNaN(value) || value < 0) {
    return emptyText
  }
  if (value === 0) {
    return '0 B'
  }
  let unitIndex = 0
  let current = value
  while (current >= 1024 && unitIndex < BYTE_UNITS.length - 1) {
    current /= 1024
    unitIndex += 1
  }
  const unit = BYTE_UNITS[unitIndex] ?? 'B'
  const fractionDigits = unitIndex === 0 ? 0 : current >= 100 ? 1 : 2
  const formatted = formatNumber(current, {
    minimumFractionDigits: 0,
    maximumFractionDigits: fractionDigits,
  })
  return `${formatted} ${unit}`
}

export function formatRemainingDuration(
  targetValue: string | number | Date | null | undefined,
  options?: { nowMs?: number; emptyText?: string; expiredText?: string },
): string {
  const emptyText = options?.emptyText ?? EMPTY_DISPLAY
  const expiredText = options?.expiredText ?? '已到期'
  const date = toValidDate(targetValue)
  if (date === null) {
    return emptyText
  }

  const nowMs = options?.nowMs ?? Date.now()
  const diffSeconds = Math.floor((date.getTime() - nowMs) / 1000)
  if (diffSeconds <= 0) {
    return expiredText
  }

  const days = Math.floor(diffSeconds / 86_400)
  const hours = Math.floor((diffSeconds % 86_400) / 3_600)
  const minutes = Math.floor((diffSeconds % 3_600) / 60)
  const seconds = diffSeconds % 60

  if (days > 0) {
    return hours > 0 ? `剩余 ${String(days)} 天 ${String(hours)} 小时` : `剩余 ${String(days)} 天`
  }
  if (hours > 0) {
    return minutes > 0 ? `剩余 ${String(hours)} 小时 ${String(minutes)} 分` : `剩余 ${String(hours)} 小时`
  }
  if (minutes > 0) {
    return seconds > 0 ? `剩余 ${String(minutes)} 分 ${String(seconds)} 秒` : `剩余 ${String(minutes)} 分`
  }
  return `剩余 ${String(seconds)} 秒`
}

/**
 * 将日期时间格式化为 Asia/Shanghai 时区的 datetime-local 控件值（YYYY-MM-DDTHH:mm:ss）。
 */
export function toShanghaiDateTimeLocalValue(value: string | number | Date | null | undefined): string {
  const date = toValidDate(value)
  if (date === null) {
    return ''
  }
  const formatted = formatDateParts(date, DEFAULT_TIME_ZONE, 'datetime')
  return formatted.replace(' ', 'T')
}

/**
 * 将 Asia/Shanghai 时区的 datetime-local 控件值（YYYY-MM-DDTHH:mm 或 YYYY-MM-DDTHH:mm:ss）转换为 UTC ISO 字符串。
 */
export function parseShanghaiDateTimeLocalToIso(rawValue: string): string | null {
  const trimmed = rawValue.trim()
  if (!trimmed) {
    return null
  }
  const normalized = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$/.test(trimmed) ? `${trimmed}:00` : trimmed
  if (!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}$/.test(normalized)) {
    return null
  }
  const parsed = new Date(`${normalized}+08:00`)
  if (Number.isNaN(parsed.getTime())) {
    return null
  }
  return parsed.toISOString()
}
