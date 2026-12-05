import { EMPTY_DISPLAY, formatDate, formatDateTime, formatNumber, formatPercent } from '@/lib/format'

describe('lib/format.ts zh-CN 格式化工具', () => {
  test('formatDateTime 按 Asia/Shanghai 格式化为 YYYY-MM-DD HH:mm:ss 并处理跨日零点、空值与非法值', () => {
    expect(formatDateTime('2026-12-04T08:30:00Z')).toBe('2026-12-04 16:30:00')
    expect(formatDateTime('2026-12-04T16:00:00Z')).toBe('2026-12-05 00:00:00')
    expect(formatDateTime(null)).toBe(EMPTY_DISPLAY)
    expect(formatDateTime(undefined)).toBe(EMPTY_DISPLAY)
    expect(formatDateTime('')).toBe(EMPTY_DISPLAY)
    expect(formatDateTime(null, { emptyText: '从未登录' })).toBe('从未登录')
    expect(formatDateTime('not-a-date', { emptyText: '从未登录' })).toBe('从未登录')
  })

  test('formatDate 按 Asia/Shanghai 格式化为 YYYY-MM-DD 并处理跨日与空值', () => {
    expect(formatDate('2026-12-04T18:30:00Z')).toBe('2026-12-05')
    expect(formatDate('2026-12-04T08:30:00Z')).toBe('2026-12-04')
    expect(formatDate(null)).toBe(EMPTY_DISPLAY)
  })

  test('formatNumber 与 formatPercent 按 zh-CN 格式化数字与百分比', () => {
    expect(formatNumber(1234567)).toBe('1,234,567')
    expect(formatNumber(null)).toBe(EMPTY_DISPLAY)
    expect(formatPercent(0.256)).toBe('25.6%')
    expect(formatPercent(undefined)).toBe(EMPTY_DISPLAY)
  })
})
