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

  const year = parts.get('year') ?? ''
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
