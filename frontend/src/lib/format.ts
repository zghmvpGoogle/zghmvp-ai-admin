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

export function formatDateTime(value: string | number | Date | null | undefined, options?: FormatDateOptions): string {
  const emptyText = options?.emptyText ?? EMPTY_DISPLAY
  const date = toValidDate(value)
  if (date === null) {
    return emptyText
  }

  return new Intl.DateTimeFormat(DEFAULT_LOCALE, {
    timeZone: options?.timeZone ?? DEFAULT_TIME_ZONE,
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
    hour12: false,
  }).format(date)
}

export function formatDate(value: string | number | Date | null | undefined, options?: FormatDateOptions): string {
  const emptyText = options?.emptyText ?? EMPTY_DISPLAY
  const date = toValidDate(value)
  if (date === null) {
    return emptyText
  }

  return new Intl.DateTimeFormat(DEFAULT_LOCALE, {
    timeZone: options?.timeZone ?? DEFAULT_TIME_ZONE,
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
  }).format(date)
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
