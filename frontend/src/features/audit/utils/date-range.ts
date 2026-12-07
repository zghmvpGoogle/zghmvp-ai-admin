import { AUDIT_DEFAULT_RANGE_DAYS, AUDIT_MAX_RANGE_DAYS } from '@/features/audit/constants'
import { formatDate } from '@/lib/format'

const DATE_PATTERN = /^\d{4}-\d{2}-\d{2}$/
const DAY_MS = 24 * 60 * 60 * 1000

export interface AuditDateRange {
  readonly from: string
  readonly to: string
}

export function isValidDateInput(value: string): boolean {
  if (!DATE_PATTERN.test(value)) {
    return false
  }
  const parsed = Date.parse(`${value}T00:00:00+08:00`)
  return !Number.isNaN(parsed)
}

export function buildDefaultAuditDateRange(now: Date = new Date()): AuditDateRange {
  const endDate = formatDate(now)
  const startDate = formatDate(new Date(now.getTime() - (AUDIT_DEFAULT_RANGE_DAYS - 1) * DAY_MS))
  return { from: startDate, to: endDate }
}

export function validateAuditDateRange(fromDate: string, toDate: string): string | null {
  const from = fromDate.trim()
  const to = toDate.trim()
  if (!from || !to) {
    return '时间范围为必填项，请选择开始与结束日期'
  }
  if (!isValidDateInput(from) || !isValidDateInput(to)) {
    return '时间格式不正确，请重新选择日期'
  }
  const fromMs = Date.parse(`${from}T00:00:00+08:00`)
  const toMs = Date.parse(`${to}T23:59:59+08:00`)
  if (fromMs > toMs) {
    return '开始日期不能晚于结束日期'
  }
  const spanDays = (toMs - fromMs) / DAY_MS
  if (spanDays > AUDIT_MAX_RANGE_DAYS) {
    return `查询时间跨度不能超过 ${String(AUDIT_MAX_RANGE_DAYS)} 天，请缩小时间范围`
  }
  return null
}

export function toAuditApiDateRange(
  fromDate: string,
  toDate: string,
): {
  occurred_from: string
  occurred_to: string
} {
  return {
    occurred_from: `${fromDate.trim()}T00:00:00+08:00`,
    occurred_to: `${toDate.trim()}T23:59:59.999999+08:00`,
  }
}
