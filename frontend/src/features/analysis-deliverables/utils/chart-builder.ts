import type { JsonValue, Scalar } from '@/api/generated/model'
import type { ChartThemeTokens } from '@/components/charts/chart-theme'
import type { ECElementEvent } from '@/components/charts/echarts-runtime'
import { EMPTY_DISPLAY, formatNumber } from '@/lib/format'

export type DeliverableChartType = 'bar' | 'line' | 'pie' | 'scatter' | 'heatmap' | 'funnel' | 'boxplot'

export const DELIVERABLE_CHART_TYPE_LABELS: Readonly<Record<DeliverableChartType, string>> = {
  bar: '柱状图',
  line: '折线图',
  pie: '饼图',
  scatter: '散点图',
  heatmap: '矩阵热力图',
  funnel: '漏斗图',
  boxplot: '箱线图',
}

export const EXTENDED_CHART_TYPES: ReadonlySet<DeliverableChartType> = new Set([
  'scatter',
  'heatmap',
  'funnel',
  'boxplot',
])

export type DeliverableRow = Record<string, Scalar | null>
export type DeliverableColumns = Record<string, string>

export interface BuiltChartResult {
  option: Record<string, unknown> | null
  issue: string | null
  primaryDimensionField: string | null
  secondaryDimensionField: string | null
  categoryValues: string[]
}

export interface MetricDisplayInfo {
  label: string
  value: number | string | null
  secondaryStats: Array<{ label: string; value: string }>
  issue: string | null
  missingMetricColumn?: string | null
}

function isNumericDtype(dtype: string | undefined): boolean {
  if (!dtype) {
    return false
  }
  const lower = dtype.toLowerCase()
  return (
    lower.includes('int') ||
    lower.includes('float') ||
    lower.includes('decimal') ||
    lower.includes('num') ||
    lower.includes('double')
  )
}

function toFiniteNumber(value: unknown): number | null {
  if (typeof value === 'number' && Number.isFinite(value)) {
    return value
  }
  if (typeof value === 'string' && value.trim() !== '') {
    const parsed = Number(value)
    return Number.isFinite(parsed) ? parsed : null
  }
  return null
}

function formatScalarLabel(value: Scalar | null | undefined, fallback: string): string {
  if (value === null || value === undefined || value === '') {
    return fallback
  }
  if (typeof value === 'boolean') {
    return value ? '是' : '否'
  }
  if (typeof value === 'number') {
    return formatNumber(value, { maximumFractionDigits: 4 })
  }
  return value
}

export function resolveChartTypeFromConfig(
  chartConfig: Record<string, JsonValue> | undefined,
  fallback: DeliverableChartType = 'bar',
): DeliverableChartType {
  const raw = chartConfig?.chart_type
  if (typeof raw !== 'string') {
    return fallback
  }
  switch (raw) {
    case 'bar':
    case 'line':
    case 'pie':
    case 'scatter':
    case 'heatmap':
    case 'funnel':
    case 'boxplot':
      return raw
    default:
      return fallback
  }
}

function readConfigString(config: Record<string, JsonValue> | undefined, key: string): string | null {
  const val = config?.[key]
  return typeof val === 'string' && val.trim() ? val.trim() : null
}

function readConfigStringArray(config: Record<string, JsonValue> | undefined, key: string): string[] {
  const val = config?.[key]
  if (!Array.isArray(val)) {
    return []
  }
  return val.filter((item): item is string => typeof item === 'string' && item.trim() !== '').map((s) => s.trim())
}

function classifyColumns(columns: DeliverableColumns, rows: readonly DeliverableRow[]) {
  const colNames = Object.keys(columns)
  const inferredCols = colNames.length > 0 ? colNames : Object.keys(rows[0] ?? {})
  const numericCols: string[] = []
  const categoricalCols: string[] = []

  for (const col of inferredCols) {
    const dtypeNumeric = isNumericDtype(columns[col])
    const sampleNumeric = rows.some((row) => typeof row[col] === 'number')
    if (dtypeNumeric || sampleNumeric) {
      numericCols.push(col)
    } else {
      categoricalCols.push(col)
    }
  }

  return { allCols: inferredCols, numericCols, categoricalCols }
}

function computeQuartile(sorted: readonly number[], q: number): number {
  if (sorted.length === 0) {
    return 0
  }
  const pos = (sorted.length - 1) * q
  const lower = Math.floor(pos)
  const upper = Math.ceil(pos)
  const lowVal = sorted[lower] ?? 0
  const highVal = sorted[upper] ?? lowVal
  if (lower === upper) {
    return lowVal
  }
  return lowVal + (highVal - lowVal) * (pos - lower)
}

function computeFiveNumberSummary(values: readonly number[]): [number, number, number, number, number] {
  const sorted = [...values].sort((a, b) => a - b)
  const min = sorted[0] ?? 0
  const max = sorted[sorted.length - 1] ?? 0
  return [
    Number(min.toFixed(4)),
    Number(computeQuartile(sorted, 0.25).toFixed(4)),
    Number(computeQuartile(sorted, 0.5).toFixed(4)),
    Number(computeQuartile(sorted, 0.75).toFixed(4)),
    Number(max.toFixed(4)),
  ]
}

export function buildDeliverableChartOption({
  chartType,
  rows,
  columns,
  chartConfig,
  ariaLabel,
  themeTokens,
}: {
  chartType: DeliverableChartType
  rows: readonly DeliverableRow[]
  columns: DeliverableColumns
  chartConfig?: Record<string, JsonValue>
  ariaLabel: string
  themeTokens?: ChartThemeTokens
}): BuiltChartResult {
  if (rows.length === 0) {
    return {
      option: null,
      issue: null,
      primaryDimensionField: null,
      secondaryDimensionField: null,
      categoryValues: [],
    }
  }

  const { allCols, numericCols, categoricalCols } = classifyColumns(columns, rows)
  const xConfig = readConfigString(chartConfig, 'x_field') ?? readConfigString(chartConfig, 'category_field')
  const yConfig = readConfigString(chartConfig, 'y_field')
  const valueConfig = readConfigString(chartConfig, 'value_field')
  const rawMeasuresConfig = readConfigStringArray(chartConfig, 'measures')
  const missingExplicitMeasures = rawMeasuresConfig.filter((col) => !allCols.includes(col))
  const missingExplicitFields: string[] = [...missingExplicitMeasures]
  if (xConfig && !allCols.includes(xConfig)) missingExplicitFields.push(xConfig)
  if (yConfig && !allCols.includes(yConfig)) missingExplicitFields.push(yConfig)
  if (valueConfig && !allCols.includes(valueConfig)) missingExplicitFields.push(valueConfig)
  if (missingExplicitFields.length > 0) {
    const uniqMissing = [...new Set(missingExplicitFields)]
    return {
      option: null,
      issue: `图表显式配置的字段「${uniqMissing.join('、')}」不存在或已失效，已禁止自动替换为其他列，请重新配置字段。`,
      primaryDimensionField: null,
      secondaryDimensionField: null,
      categoryValues: [],
    }
  }
  const measuresConfig = rawMeasuresConfig

  const aria = { enabled: true, label: { description: ariaLabel } }
  const legend = { type: 'scroll', top: 0 } as const

  if (chartType === 'bar' || chartType === 'line') {
    const dimField = (xConfig && allCols.includes(xConfig) ? xConfig : (categoricalCols[0] ?? allCols[0])) ?? null
    const measures =
      measuresConfig.length > 0
        ? measuresConfig
        : yConfig && allCols.includes(yConfig)
          ? [yConfig]
          : valueConfig && allCols.includes(valueConfig)
            ? [valueConfig]
            : numericCols.filter((c) => c !== dimField)

    if (measures.length === 0) {
      return {
        option: null,
        issue: '当前节点结果缺少可用于绘图的数值度量列',
        primaryDimensionField: dimField,
        secondaryDimensionField: null,
        categoryValues: [],
      }
    }

    const categories = rows.map((row, idx) =>
      dimField ? formatScalarLabel(row[dimField], `项 ${formatNumber(idx + 1)}`) : `项 ${formatNumber(idx + 1)}`,
    )

    return {
      option: {
        aria,
        tooltip: { trigger: 'axis', renderMode: 'richText' },
        legend: { ...legend, data: measures },
        grid: { top: 40, left: 52, right: 20, bottom: 32 },
        xAxis: { type: 'category', data: categories, axisLabel: { hideOverlap: true } },
        yAxis: { type: 'value' },
        series: measures.map((measure) => ({
          type: chartType,
          name: measure,
          smooth: chartType === 'line' ? false : undefined,
          data: rows.map((row) => toFiniteNumber(row[measure]) ?? '-'),
        })),
      },
      issue: null,
      primaryDimensionField: dimField,
      secondaryDimensionField: null,
      categoryValues: [...new Set(categories)],
    }
  }

  if (chartType === 'pie' || chartType === 'funnel') {
    const dimField = (xConfig && allCols.includes(xConfig) ? xConfig : (categoricalCols[0] ?? allCols[0])) ?? null
    const measure =
      (valueConfig && allCols.includes(valueConfig)
        ? valueConfig
        : yConfig && allCols.includes(yConfig)
          ? yConfig
          : (measuresConfig[0] ?? numericCols.find((c) => c !== dimField) ?? numericCols[0])) ?? null

    if (!measure) {
      return {
        option: null,
        issue: `${DELIVERABLE_CHART_TYPE_LABELS[chartType]}需要至少一个数值度量列`,
        primaryDimensionField: dimField,
        secondaryDimensionField: null,
        categoryValues: [],
      }
    }

    const items = rows.map((row, idx) => ({
      name: dimField ? formatScalarLabel(row[dimField], `项 ${formatNumber(idx + 1)}`) : `项 ${formatNumber(idx + 1)}`,
      value: toFiniteNumber(row[measure]) ?? 0,
    }))

    if (items.some((item) => item.value < 0)) {
      return {
        option: null,
        issue: `${DELIVERABLE_CHART_TYPE_LABELS[chartType]}仅支持非负数值`,
        primaryDimensionField: dimField,
        secondaryDimensionField: null,
        categoryValues: [],
      }
    }

    const categoryValues = [...new Set(items.map((item) => item.name))]

    if (chartType === 'pie') {
      return {
        option: {
          aria,
          tooltip: { trigger: 'item', renderMode: 'richText' },
          legend: { ...legend, data: categoryValues },
          series: [
            {
              type: 'pie',
              name: measure,
              radius: '60%',
              center: ['50%', '58%'],
              data: items,
            },
          ],
        },
        issue: null,
        primaryDimensionField: dimField,
        secondaryDimensionField: null,
        categoryValues,
      }
    }

    const sortedFunnel = [...items].sort((a, b) => b.value - a.value)
    return {
      option: {
        aria,
        tooltip: { trigger: 'item', renderMode: 'richText' },
        legend: { ...legend, data: sortedFunnel.map((item) => item.name) },
        series: [
          {
            type: 'funnel',
            name: measure,
            left: '12%',
            top: 40,
            bottom: 20,
            width: '76%',
            sort: 'descending',
            gap: 2,
            label: { show: true, position: 'inside' },
            data: sortedFunnel,
          },
        ],
      },
      issue: null,
      primaryDimensionField: dimField,
      secondaryDimensionField: null,
      categoryValues,
    }
  }

  if (chartType === 'scatter') {
    const xField = (xConfig && allCols.includes(xConfig) ? xConfig : (numericCols[0] ?? allCols[0])) ?? null
    const yField =
      (yConfig && allCols.includes(yConfig)
        ? yConfig
        : valueConfig && allCols.includes(valueConfig)
          ? valueConfig
          : (numericCols.find((c) => c !== xField) ?? numericCols[0])) ?? null
    const labelField = categoricalCols[0] ?? null

    if (!xField || !yField) {
      return {
        option: null,
        issue: '散点图需要至少两个字段用于横纵坐标映射',
        primaryDimensionField: labelField,
        secondaryDimensionField: null,
        categoryValues: [],
      }
    }

    const xIsNumeric = numericCols.includes(xField)
    const points = rows.map((row, idx) => {
      const label = labelField
        ? formatScalarLabel(row[labelField], `样本 ${formatNumber(idx + 1)}`)
        : `样本 ${formatNumber(idx + 1)}`
      const xVal = xIsNumeric ? (toFiniteNumber(row[xField]) ?? idx) : idx
      const yVal = toFiniteNumber(row[yField]) ?? 0
      return {
        name: label,
        value: [xVal, yVal],
      }
    })

    const categoryValues = labelField
      ? [...new Set(rows.map((row, idx) => formatScalarLabel(row[labelField], `样本 ${formatNumber(idx + 1)}`)))]
      : []

    return {
      option: {
        aria,
        tooltip: { trigger: 'item', renderMode: 'richText' },
        grid: { top: 28, left: 52, right: 24, bottom: 36 },
        xAxis: { type: 'value', name: xField },
        yAxis: { type: 'value', name: yField },
        series: [
          {
            type: 'scatter',
            name: `${xField} × ${yField}`,
            symbolSize: 10,
            data: points,
          },
        ],
      },
      issue: null,
      primaryDimensionField: labelField ?? xField,
      secondaryDimensionField: null,
      categoryValues,
    }
  }

  if (chartType === 'heatmap') {
    // 非地理矩阵热力图：横轴维度 × 纵轴维度 × 数值强度
    const xField = (xConfig && allCols.includes(xConfig) ? xConfig : (categoricalCols[0] ?? allCols[0])) ?? null
    const yField = yConfig && allCols.includes(yConfig) ? yConfig : (categoricalCols.find((c) => c !== xField) ?? null)
    const valueField =
      (valueConfig && allCols.includes(valueConfig) ? valueConfig : (measuresConfig[0] ?? numericCols[0])) ?? null

    if (!xField || !valueField) {
      return {
        option: null,
        issue: '矩阵热力图需要维度字段与数值强度字段',
        primaryDimensionField: xField,
        secondaryDimensionField: yField,
        categoryValues: [],
      }
    }

    const xLabels = [...new Set(rows.map((row, idx) => formatScalarLabel(row[xField], `列 ${formatNumber(idx + 1)}`)))]
    const yLabels = yField
      ? [...new Set(rows.map((row, idx) => formatScalarLabel(row[yField], `行 ${formatNumber(idx + 1)}`)))]
      : [valueField]

    const xIndex = new Map(xLabels.map((label, idx) => [label, idx]))
    const yIndex = new Map(yLabels.map((label, idx) => [label, idx]))

    let minVal = Number.POSITIVE_INFINITY
    let maxVal = Number.NEGATIVE_INFINITY
    const matrixData: Array<[number, number, number]> = []

    rows.forEach((row, idx) => {
      const xl = formatScalarLabel(row[xField], `列 ${formatNumber(idx + 1)}`)
      const yl = yField ? formatScalarLabel(row[yField], `行 ${formatNumber(idx + 1)}`) : valueField
      const v = toFiniteNumber(row[valueField]) ?? 0
      if (v < minVal) minVal = v
      if (v > maxVal) maxVal = v
      matrixData.push([xIndex.get(xl) ?? 0, yIndex.get(yl) ?? 0, v])
    })

    if (!Number.isFinite(minVal) || !Number.isFinite(maxVal)) {
      minVal = 0
      maxVal = 1
    }
    if (minVal === maxVal) {
      maxVal = minVal + 1
    }

    const lowColor = themeTokens?.surfaceSecondary || undefined
    const highColor = themeTokens?.palette[0] || undefined

    return {
      option: {
        aria,
        tooltip: { position: 'top', renderMode: 'richText' },
        grid: { top: 20, left: 72, right: 24, bottom: 52 },
        xAxis: { type: 'category', data: xLabels, splitArea: { show: true }, axisLabel: { hideOverlap: true } },
        yAxis: { type: 'category', data: yLabels, splitArea: { show: true } },
        visualMap: {
          min: minVal,
          max: maxVal,
          calculable: false,
          orient: 'horizontal',
          left: 'center',
          bottom: 4,
          ...(lowColor && highColor ? { inRange: { color: [lowColor, highColor] } } : {}),
        },
        series: [
          {
            type: 'heatmap',
            name: valueField,
            data: matrixData,
            label: { show: matrixData.length <= 36 },
          },
        ],
      },
      issue: null,
      primaryDimensionField: xField,
      secondaryDimensionField: yField,
      categoryValues: xLabels,
    }
  }

  // boxplot（箱线图）：按分类维度分组计算五数概括；若无分类列则按各数值列展示分布
  const groupField = xConfig && allCols.includes(xConfig) ? xConfig : (categoricalCols[0] ?? null)
  const targetMeasure =
    (valueConfig && allCols.includes(valueConfig)
      ? valueConfig
      : yConfig && allCols.includes(yConfig)
        ? yConfig
        : (measuresConfig[0] ?? numericCols[0])) ?? null

  if (!targetMeasure && numericCols.length === 0) {
    return {
      option: null,
      issue: '箱线图需要至少一个数值列以计算分位数分布',
      primaryDimensionField: groupField,
      secondaryDimensionField: null,
      categoryValues: [],
    }
  }

  let boxCategories: string[]
  let boxData: Array<[number, number, number, number, number]>

  if (groupField && targetMeasure) {
    const grouped = new Map<string, number[]>()
    rows.forEach((row, idx) => {
      const key = formatScalarLabel(row[groupField], `组 ${formatNumber(idx + 1)}`)
      const val = toFiniteNumber(row[targetMeasure])
      if (val === null) {
        return
      }
      const list = grouped.get(key)
      if (list) {
        list.push(val)
      } else {
        grouped.set(key, [val])
      }
    })
    boxCategories = [...grouped.keys()]
    boxData = boxCategories.map((cat) => computeFiveNumberSummary(grouped.get(cat) ?? [0]))
  } else {
    const colsToPlot = measuresConfig.length > 0 ? measuresConfig : numericCols
    boxCategories = colsToPlot
    boxData = colsToPlot.map((col) => {
      const vals = rows.map((row) => toFiniteNumber(row[col])).filter((v): v is number => v !== null)
      return computeFiveNumberSummary(vals.length > 0 ? vals : [0])
    })
  }

  return {
    option: {
      aria,
      tooltip: { trigger: 'item', renderMode: 'richText' },
      grid: { top: 28, left: 52, right: 20, bottom: 32 },
      xAxis: { type: 'category', data: boxCategories, axisLabel: { hideOverlap: true } },
      yAxis: { type: 'value' },
      series: [
        {
          type: 'boxplot',
          name: targetMeasure ?? '分布统计',
          data: boxData,
        },
      ],
    },
    issue: null,
    primaryDimensionField: groupField,
    secondaryDimensionField: null,
    categoryValues: groupField ? boxCategories : [],
  }
}

export function extractLinkageFromChartClick(
  params: ECElementEvent,
  context: {
    rows: readonly DeliverableRow[]
    linkageKeys: readonly string[]
    primaryDimensionField: string | null
  },
): Record<string, Scalar> | null {
  if (context.linkageKeys.length === 0) {
    return null
  }
  const matchedKey =
    (context.primaryDimensionField && context.linkageKeys.includes(context.primaryDimensionField)
      ? context.primaryDimensionField
      : context.linkageKeys[0]) ?? null

  if (!matchedKey) {
    return null
  }

  const dataIndex = typeof params.dataIndex === 'number' ? params.dataIndex : -1
  const row = dataIndex >= 0 ? context.rows[dataIndex] : undefined
  if (row && row[matchedKey] !== null && row[matchedKey] !== undefined) {
    return { [matchedKey]: row[matchedKey] }
  }

  const clickedName = typeof params.name === 'string' && params.name.trim() ? params.name.trim() : null
  if (clickedName) {
    return { [matchedKey]: clickedName }
  }

  return null
}

export function extractMetricDisplay({
  title,
  rows,
  columns,
  rowCount,
  metricSummary,
  metricColumn,
}: {
  title: string
  rows: readonly DeliverableRow[]
  columns: DeliverableColumns
  rowCount: number
  metricSummary?: Record<string, Record<string, string | number>>
  metricColumn?: string | null
}): MetricDisplayInfo {
  const explicitMetric = metricColumn?.trim() || null
  const summaryCols = metricSummary ? Object.keys(metricSummary) : []
  const { allCols, numericCols } = classifyColumns(columns, rows)

  if (explicitMetric) {
    const explicitExists =
      summaryCols.includes(explicitMetric) ||
      allCols.includes(explicitMetric) ||
      rows.some((row) => Object.hasOwn(row, explicitMetric))
    if (!explicitExists) {
      return {
        label: `${title}（${explicitMetric}）`,
        value: null,
        secondaryStats: [],
        issue: `显式配置的指标列「${explicitMetric}」不存在或已失效，已禁止替换为其他数值列或行数，请检查上游节点或重新配置指标列。`,
        missingMetricColumn: explicitMetric,
      }
    }
  }

  const targetCol = explicitMetric ?? summaryCols[0] ?? numericCols[0] ?? null

  if (!targetCol) {
    return {
      label: title,
      value: rowCount,
      secondaryStats: [{ label: '返回行数', value: formatNumber(rowCount) }],
      issue: null,
    }
  }

  const colSummary = metricSummary?.[targetCol]
  const secondaryStats: Array<{ label: string; value: string }> = []

  if (colSummary) {
    const sumNum = toFiniteNumber(colSummary.sum)
    const meanNum = toFiniteNumber(colSummary.mean)
    const minNum = toFiniteNumber(colSummary.min)
    const maxNum = toFiniteNumber(colSummary.max)
    const countNum = toFiniteNumber(colSummary.count)

    if (meanNum !== null) {
      secondaryStats.push({ label: '均值', value: formatNumber(meanNum, { maximumFractionDigits: 2 }) })
    }
    if (minNum !== null) {
      secondaryStats.push({ label: '最小', value: formatNumber(minNum, { maximumFractionDigits: 2 }) })
    }
    if (maxNum !== null) {
      secondaryStats.push({ label: '最大', value: formatNumber(maxNum, { maximumFractionDigits: 2 }) })
    }
    if (countNum !== null) {
      secondaryStats.push({ label: '样本数', value: formatNumber(countNum) })
    }

    const primaryVal = sumNum ?? (rows.length === 1 ? toFiniteNumber(rows[0]?.[targetCol]) : meanNum)
    if (primaryVal === null) {
      return {
        label: `${title}（${targetCol}）`,
        value: null,
        secondaryStats,
        issue: `指标列「${targetCol}」当前无有效数值（可能全部为空或已被脱敏/过滤），已禁止以行数替代，请检查数据口径。`,
        missingMetricColumn: explicitMetric,
      }
    }
    return {
      label: `${title}（${targetCol}）`,
      value: primaryVal,
      secondaryStats,
      issue: null,
    }
  }

  if (rows.length === 0) {
    return {
      label: `${title}（${targetCol}）`,
      value: null,
      secondaryStats: [{ label: '返回行数', value: formatNumber(rowCount) }],
      issue: explicitMetric ? `指标列「${explicitMetric}」当前无返回数据行，已禁止以行数替代指标值。` : null,
      missingMetricColumn: explicitMetric,
    }
  }

  const firstVal = rows[0]?.[targetCol]
  const numericFirst = toFiniteNumber(firstVal)
  if (explicitMetric && numericFirst === null && (typeof firstVal !== 'string' || firstVal.trim() === '')) {
    return {
      label: `${title}（${explicitMetric}）`,
      value: null,
      secondaryStats: [{ label: '返回行数', value: formatNumber(rowCount) }],
      issue: `指标列「${explicitMetric}」当前无有效取值，已禁止替换为其他数值列或行数。`,
      missingMetricColumn: explicitMetric,
    }
  }
  return {
    label: `${title}（${targetCol}）`,
    value: numericFirst ?? (typeof firstVal === 'string' ? firstVal : EMPTY_DISPLAY),
    secondaryStats: [{ label: '返回行数', value: formatNumber(rowCount) }],
    issue: null,
  }
}
