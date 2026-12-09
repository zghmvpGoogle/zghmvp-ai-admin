import { describe, expect, it } from 'vitest'

import { buildMonthlyTrendChartOption } from '@/features/assessments/utils/dashboard-charts'

describe('近 12 个月趋势图补全缺数月份', () => {
  it('类目轴固定为截至选定月份的连续 12 个月，缺数月份为 null 使折线断开', () => {
    const option = buildMonthlyTrendChartOption(
      [
        { assessment_month: '2026-10', avg_score: 80, median_score: 79, participant_count: 4 },
        { assessment_month: '2026-12', avg_score: 84, median_score: 83, participant_count: 5 },
      ],
      '2026-12',
    )
    expect(option).not.toBeNull()
    const xAxis = option?.xAxis as { data: string[] }
    expect(xAxis.data).toHaveLength(12)
    expect(xAxis.data[0]).toBe('2026-01')
    expect(xAxis.data[11]).toBe('2026-12')
    const series = option?.series as { data: (number | null)[] }[]
    expect(series[0]?.data.slice(-3)).toEqual([80, null, 84])
    expect(series[1]?.data.slice(-3)).toEqual([79, null, 83])
  })

  it('跨年时按自然月回推', () => {
    const option = buildMonthlyTrendChartOption(
      [{ assessment_month: '2027-02', avg_score: 90, median_score: 90, participant_count: 1 }],
      '2027-02',
    )
    const xAxis = option?.xAxis as { data: string[] }
    expect(xAxis.data[0]).toBe('2026-03')
    expect(xAxis.data[11]).toBe('2027-02')
  })
})
