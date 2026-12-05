import { DEFAULT_LOCALE, DEFAULT_TIME_ZONE } from '@/lib/format'

const SHANGHAI_OFFSET = '+08:00'
const DATE_TIME_LOCAL_PATTERN = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})(?::(\d{2}))?$/

export function formatIsoToShanghaiDateTimeLocal(value: string | null | undefined): string {
  if (!value) {
    return ''
  }
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) {
    return ''
  }

  const formatter = new Intl.DateTimeFormat(DEFAULT_LOCALE, {
    timeZone: DEFAULT_TIME_ZONE,
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    hourCycle: 'h23',
  })

  const parts = new Map<Intl.DateTimeFormatPartTypes, string>()
  for (const part of formatter.formatToParts(date)) {
    parts.set(part.type, part.value)
  }

  const year = parts.get('year') ?? ''
  const month = parts.get('month') ?? ''
  const day = parts.get('day') ?? ''
  const hour = parts.get('hour') ?? '00'
  const minute = parts.get('minute') ?? '00'
  if (!year || !month || !day) {
    return ''
  }

  return `${year}-${month}-${day}T${hour}:${minute}`
}

export type ExpiryValidationResult =
  | {
      ok: true
      iso: string | null
    }
  | {
      ok: false
      error: string
    }

export interface ExpiryValidationOptions {
  /** 原生 datetime-local 输入处于未填完整或格式非法状态（input.validity.badInput === true） */
  badInput?: boolean
}

export const INCOMPLETE_EXPIRY_INPUT_ERROR = '请输入完整的日期时间，或点击「清空为不到期」'

/**
 * 校验并转换 datetime-local 输入（北京时间 UTC+8）为带时区的 ISO-8601 字符串：
 * - 浏览器标记 badInput（如仅删除某一段导致输入不完整）时绝不当作 null，直接拦截报错
 * - 真正空字符串且非 badInput 时视为清空到期时间（null，永不到期）
 * - 非空值校验日期合法性且严格晚于当前时间，输出带 `+08:00` 偏移量的 ISO-8601 字符串
 */
export function validateTenantExpiryInput(
  rawValue: string,
  nowMs: number = Date.now(),
  options?: ExpiryValidationOptions,
): ExpiryValidationResult {
  if (options?.badInput === true) {
    return { ok: false, error: INCOMPLETE_EXPIRY_INPUT_ERROR }
  }

  const trimmed = rawValue.trim()
  if (trimmed === '') {
    return { ok: true, iso: null }
  }

  const match = DATE_TIME_LOCAL_PATTERN.exec(trimmed)
  if (match === null) {
    return { ok: false, error: '请输入合法的日期时间' }
  }

  const [, yearStr, monthStr, dayStr, hourStr, minuteStr, secondStr = '00'] = match
  if (!yearStr || !monthStr || !dayStr || !hourStr || !minuteStr) {
    return { ok: false, error: '请输入合法的日期时间' }
  }

  const year = Number.parseInt(yearStr, 10)
  const month = Number.parseInt(monthStr, 10)
  const day = Number.parseInt(dayStr, 10)
  const hour = Number.parseInt(hourStr, 10)
  const minute = Number.parseInt(minuteStr, 10)
  const second = Number.parseInt(secondStr, 10)

  if (month < 1 || month > 12 || day < 1 || day > 31 || hour > 23 || minute > 59 || second > 59) {
    return { ok: false, error: '请输入合法的日期时间' }
  }

  // 核对日历日期未发生跨月溢出（例如 2 月 30 日）
  const calendarCheck = new Date(Date.UTC(year, month - 1, day, hour, minute, second))
  if (
    calendarCheck.getUTCFullYear() !== year ||
    calendarCheck.getUTCMonth() !== month - 1 ||
    calendarCheck.getUTCDate() !== day
  ) {
    return { ok: false, error: '请输入合法的日期时间' }
  }

  const iso = `${yearStr}-${monthStr}-${dayStr}T${hourStr}:${minuteStr}:${secondStr}${SHANGHAI_OFFSET}`
  const timestampMs = Date.parse(iso)
  if (Number.isNaN(timestampMs)) {
    return { ok: false, error: '请输入合法的日期时间' }
  }

  if (timestampMs <= nowMs) {
    return { ok: false, error: '到期时间必须晚于当前时间' }
  }

  return { ok: true, iso }
}
