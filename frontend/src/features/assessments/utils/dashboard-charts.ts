/**
 * 考核看板 ECharts 配置构造器（纯函数，无 ECharts 运行时依赖，严禁写死颜色值）。
 * 所有色彩由 <Chart> 注入的 DESIGN.md 主题令牌（--chart-1..--chart-8、--foreground、--muted 等）自动提供。
 */

import type {
  AssessmentDashboardDepartmentAverage,
  AssessmentDashboardMonthlyTrendPoint,
  AssessmentDashboardScoreBucket,
} from '@/api/generated/model'
import type { AppChartOption } from '@/components/charts/echarts-runtime'
import { formatNumber, formatPercent } from '@/lib/format'

function formatScoreValue(value: number): string {
  return formatNumber(value, { minimumFractionDigits: 2, maximumFractionDigits: 2 })
}

function escapeHtml(text: string): string {
  return text
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;')
    .replaceAll("'", '&#39;')
}

/**
 * 1) 得分分布柱状图（每 10 分一档）。
 */
export function buildScoreDistributionChartOption(
  buckets: readonly AssessmentDashboardScoreBucket[],
): AppChartOption | null {
  if (buckets.length === 0) {
    return null
  }

  return {
    grid: {
      top: 28,
      right: 16,
      bottom: 36,
      left: 44,
    },
    tooltip: {
      trigger: 'axis',
      axisPointer: { type: 'shadow' },
      formatter: (params: unknown) => {
        const list = Array.isArray(params) ? params : [params]
        const first = list[0] as { dataIndex?: number } | undefined
        const bucket = typeof first?.dataIndex === 'number' ? buckets[first.dataIndex] : undefined
        if (!bucket) {
          return ''
        }
        return [
          `<div style="font-weight:600;margin-bottom:4px;">${escapeHtml(bucket.label)}</div>`,
          `<div>参评人数：<strong>${formatNumber(bucket.count)} 人</strong></div>`,
          `<div>占比：<strong>${formatPercent(bucket.ratio, { maximumFractionDigits: 1 })}</strong></div>`,
        ].join('')
      },
    },
    xAxis: {
      type: 'category',
      data: buckets.map((b) => b.label),
      axisLabel: {
        interval: 0,
      },
    },
    yAxis: {
      type: 'value',
      name: '人数',
      minInterval: 1,
    },
    series: [
      {
        name: '参评人数',
        type: 'bar',
        barMaxWidth: 40,
        itemStyle: {
          borderRadius: [4, 4, 0, 0],
        },
        label: {
          show: true,
          position: 'top',
          formatter: (param: { value?: unknown }) => {
            const val = typeof param.value === 'number' ? param.value : Number(param.value)
            return Number.isFinite(val) && val > 0 ? formatNumber(val) : ''
          },
        },
        data: buckets.map((b) => b.count),
      },
    ],
  }
}

/**
 * 2) 各固化部门平均分对比横向条形图（最高均分置顶，避免中文长部门名在横轴拥挤）。
 */
export function buildDepartmentComparisonChartOption(
  departments: readonly AssessmentDashboardDepartmentAverage[],
): AppChartOption | null {
  if (departments.length === 0) {
    return null
  }

  // ECharts 横向条形图 Y 轴自下而上排列，反转后将均分最高的部门置顶
  const ordered = [...departments].reverse()

  return {
    grid: {
      top: 16,
      right: 52,
      bottom: 32,
      left: 16,
      outerBoundsMode: 'same',
      outerBoundsContain: 'axisLabel',
    },
    tooltip: {
      trigger: 'axis',
      axisPointer: { type: 'shadow' },
      formatter: (params: unknown) => {
        const list = Array.isArray(params) ? params : [params]
        const first = list[0] as { dataIndex?: number } | undefined
        const dept = typeof first?.dataIndex === 'number' ? ordered[first.dataIndex] : undefined
        if (!dept) {
          return ''
        }
        return [
          `<div style="font-weight:600;margin-bottom:4px;">${escapeHtml(dept.department_name)}</div>`,
          `<div>平均分：<strong>${formatScoreValue(dept.avg_score)} 分</strong></div>`,
          `<div>参评人数：<strong>${formatNumber(dept.participant_count)} 人</strong></div>`,
          `<div>最高 / 最低：${formatScoreValue(dept.max_score)} / ${formatScoreValue(dept.min_score)} 分</div>`,
        ].join('')
      },
    },
    xAxis: {
      type: 'value',
      name: '平均分',
      axisLabel: {
        formatter: (value: number) => formatNumber(value, { maximumFractionDigits: 1 }),
      },
    },
    yAxis: {
      type: 'category',
      data: ordered.map((d) => d.department_name),
      axisLabel: {
        width: 112,
        overflow: 'truncate',
      },
    },
    series: [
      {
        name: '部门平均分',
        type: 'bar',
        barMaxWidth: 24,
        itemStyle: {
          borderRadius: [0, 4, 4, 0],
        },
        label: {
          show: true,
          position: 'right',
          formatter: (param: { value?: unknown }) => {
            const val = typeof param.value === 'number' ? param.value : Number(param.value)
            return Number.isFinite(val) ? formatScoreValue(val) : ''
          },
        },
        data: ordered.map((d) => d.avg_score),
      },
    ],
  }
}

const TREND_MONTH_COUNT = 12

function shiftYearMonth(yearMonth: string, delta: number): string {
  const [yearText, monthText] = yearMonth.split('-')
  const total = Number(yearText) * 12 + (Number(monthText) - 1) + delta
  const year = Math.floor(total / 12)
  const month = (total % 12) + 1
  return `${String(year).padStart(4, '0')}-${String(month).padStart(2, '0')}`
}

/**
 * 3) 近 12 个月平均分与中位数趋势折线图：类目轴固定为截至 endMonth 的连续 12 个月，
 *    缺数月份填 null 使折线断开，不把不相邻的月份连成一条看似连续的线。
 */
export function buildMonthlyTrendChartOption(
  points: readonly AssessmentDashboardMonthlyTrendPoint[],
  endMonth: string | null | undefined,
  protectedMonths: readonly string[] = [],
): AppChartOption | null {
  if (points.length === 0) {
    return null
  }
  // 截止月份取看板选定月份；缺省时取趋势数据中最新的月份
  const anchorMonth =
    endMonth ?? points.reduce((max, pt) => (pt.assessment_month > max ? pt.assessment_month : max), '')
  const byMonth = new Map(points.map((pt) => [pt.assessment_month, pt]))
  const months = Array.from({ length: TREND_MONTH_COUNT }, (_, idx) =>
    shiftYearMonth(anchorMonth, idx - (TREND_MONTH_COUNT - 1)),
  )
  const slots = months.map((month) => byMonth.get(month))

  return {
    grid: {
      top: 36,
      right: 20,
      bottom: 32,
      left: 48,
    },
    legend: {
      top: 0,
      right: 8,
      data: ['平均分', '中位数'],
    },
    tooltip: {
      trigger: 'axis',
      formatter: (params: unknown) => {
        const list = Array.isArray(params) ? params : [params]
        const first = list[0] as { dataIndex?: number } | undefined
        const pt = typeof first?.dataIndex === 'number' ? slots[first.dataIndex] : undefined
        if (!pt) {
          const month = typeof first?.dataIndex === 'number' ? months[first.dataIndex] : undefined
          if (month && protectedMonths.includes(month)) {
            return `<div>${escapeHtml(month)}</div><div>— 小样本保护</div>`
          }
          return month ? `<div style="font-weight:600;">${escapeHtml(month)}</div><div>暂无考核数据</div>` : ''
        }
        return [
          `<div style="font-weight:600;margin-bottom:4px;">${escapeHtml(pt.assessment_month)}</div>`,
          `<div>平均分：<strong>${formatScoreValue(pt.avg_score)} 分</strong></div>`,
          `<div>中位数：<strong>${formatScoreValue(pt.median_score)} 分</strong></div>`,
          `<div>参评人数：<strong>${formatNumber(pt.participant_count)} 人</strong></div>`,
        ].join('')
      },
    },
    xAxis: {
      type: 'category',
      boundaryGap: false,
      data: months,
    },
    yAxis: {
      type: 'value',
      name: '分数',
      scale: true,
      axisLabel: {
        formatter: (value: number) => formatNumber(value, { maximumFractionDigits: 1 }),
      },
    },
    series: [
      {
        name: '平均分',
        type: 'line',
        smooth: true,
        symbol: 'circle',
        symbolSize: 7,
        lineStyle: { width: 2 },
        areaStyle: { opacity: 0.1 },
        data: slots.map((pt) => pt?.avg_score ?? null),
      },
      {
        name: '中位数',
        type: 'line',
        smooth: true,
        symbol: 'circle',
        symbolSize: 6,
        lineStyle: { width: 1.5, type: 'dashed' },
        data: slots.map((pt) => pt?.median_score ?? null),
      },
    ],
  }
}
