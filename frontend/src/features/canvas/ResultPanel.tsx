import { Button, Chip, Tabs } from '@heroui/react'
import {
  AlertTriangle,
  ChevronDown,
  ChevronRight,
  ChevronUp,
  Crosshair,
  Gauge,
  GitBranch,
  Layers,
  X,
  Zap,
} from 'lucide-react'
import { useEffect, useMemo, useRef, useState } from 'react'
import type { ChartConfig, NodeResult, NodeResultEvaluation, NodeStatus, Scalar } from '@/api/generated/model'
import { Chart } from '@/components/charts/Chart'
import {
  buildChartBrushConfig,
  buildEffectiveChartSelection,
  canEnableChartSelection,
  computeDrillView,
  extractBrushedValuesFromEvent,
  formatSelectionPredicatesSummary,
  readDrillHierarchy,
  type ChartBranchSelection,
  type ChartBrushSelection,
  type ChartDrillCrumb,
} from '@/components/charts/chart-interactions'
import { readChartThemeTokens } from '@/components/charts/chart-theme'
import type { ECElementEvent } from '@/components/charts/echarts-runtime'
import { KpiCard } from '@/components/charts/KpiCard'
import { PivotTable, pivotIssue } from '@/components/charts/PivotTable'
import { ProTable } from '@/components/common/ProTable'
import { EMPTY_DISPLAY, formatNumber, formatPercent } from '@/lib/format'
import { isSource, modes, protection, rowSummary, type Display, type PortResult, type Step } from './model'
import { NodeDiffPanel, type InspectNodeDiffFn, type NodeDiffPanelContext } from './NodeDiffPanel'
import { extractNodeEvidence, NodeEvidencePanel, type PortResultWithEvidence } from './NodeEvidencePanel'
import { stateLabels } from './run'
import { formatDataType } from './schema'

export type ResultView = '数据' | '结构' | '质量' | '差异核查' | '日志'

export const RESULT_VIEWS: readonly ResultView[] = ['数据', '结构', '质量', '日志']
export const RESULT_VIEWS_WITH_DIFF: readonly ResultView[] = ['数据', '结构', '质量', '差异核查', '日志']

function cell(v: Scalar | null | undefined) {
  return typeof v === 'number'
    ? formatNumber(v, { maximumFractionDigits: 6 })
    : typeof v === 'boolean'
      ? v
        ? '是'
        : '否'
      : (v ?? '—')
}

let extendedChartsLoaded = false
let extendedChartsPromise: Promise<void> | null = null

function loadExtendedChartsRuntime(): Promise<void> {
  if (extendedChartsLoaded) {
    return Promise.resolve()
  }
  if (!extendedChartsPromise) {
    extendedChartsPromise = import('./extendedCharts')
      .then((mod) => {
        mod.registerExtendedCharts()
        extendedChartsLoaded = true
      })
      .catch((error: unknown) => {
        extendedChartsPromise = null
        throw error
      })
  }
  return extendedChartsPromise
}

function linearQuantile(sorted: readonly number[], q: number): number {
  if (sorted.length === 0) return 0
  const pos = (sorted.length - 1) * q
  const lower = Math.floor(pos)
  const upper = Math.ceil(pos)
  const lowVal = sorted[lower] ?? 0
  const highVal = sorted[upper] ?? lowVal
  if (lower === upper) return lowVal
  return lowVal + (highVal - lowVal) * (pos - lower)
}

/** 计算箱线图五数概括：[最小值, 下四分位 Q1, 中位数, 上四分位 Q3, 最大值]。 */
export function computeFiveNumberSummary(values: readonly number[]): [number, number, number, number, number] | null {
  const finite = values.filter((v) => Number.isFinite(v)).sort((a, b) => a - b)
  if (finite.length === 0) return null
  return [
    finite[0] ?? 0,
    linearQuantile(finite, 0.25),
    linearQuantile(finite, 0.5),
    linearQuantile(finite, 0.75),
    finite[finite.length - 1] ?? 0,
  ]
}

function ResponsiveChart({
  option,
  ariaLabel,
  minHeight = 200,
  extended = false,
  onItemClick,
  onBrushEnd,
  onBrushSelected,
}: {
  option: Record<string, unknown>
  ariaLabel: string
  minHeight?: number
  extended?: boolean
  onItemClick?: (params: ECElementEvent) => void
  onBrushEnd?: (params: unknown) => void
  onBrushSelected?: (params: unknown) => void
}) {
  const hostRef = useRef<HTMLDivElement>(null)
  const [height, setHeight] = useState(240)
  const [loaded, setLoaded] = useState(extendedChartsLoaded)
  const [runtimeError, setRuntimeError] = useState<string | null>(null)
  const ready = !extended || extendedChartsLoaded || loaded

  useEffect(() => {
    if (!extended || extendedChartsLoaded) {
      return
    }
    let cancelled = false
    void loadExtendedChartsRuntime()
      .then(() => {
        if (!cancelled) {
          setLoaded(true)
          setRuntimeError(null)
        }
      })
      .catch(() => {
        if (!cancelled) {
          setRuntimeError('扩展图表引擎加载失败，请重试。')
        }
      })
    return () => {
      cancelled = true
    }
  }, [extended])

  useEffect(() => {
    const el = hostRef.current
    if (!el || typeof ResizeObserver === 'undefined') return
    const observer = new ResizeObserver(([entry]) => {
      const next = Math.floor(entry?.contentRect.height ?? 0)
      if (next >= minHeight) setHeight(next)
    })
    observer.observe(el)
    return () => {
      observer.disconnect()
    }
  }, [minHeight])

  return (
    <div ref={hostRef} className="min-h-[200px] w-full flex-1">
      {runtimeError ? (
        <p role="alert" className="p-3 text-xs text-danger">
          {runtimeError}
        </p>
      ) : !ready ? (
        <p role="status" className="p-3 text-xs text-muted">
          正在加载图表引擎…
        </p>
      ) : (
        <Chart
          height={height}
          ariaLabel={ariaLabel}
          option={option}
          onItemClick={onItemClick}
          onBrushEnd={onBrushEnd}
          onBrushSelected={onBrushSelected}
        />
      )}
    </div>
  )
}

export function ResultTable({ result }: { result: PortResult }) {
  const [{ page, page_size }, setPage] = useState({ page: 1, page_size: 50 })
  const totalPages = Math.max(1, Math.ceil(result.rows.length / page_size))
  const safePage = Math.max(1, Math.min(page, totalPages))
  if (page !== safePage) {
    setPage({ page: safePage, page_size })
  }
  const start = (safePage - 1) * page_size
  const rows = result.rows.slice(start, start + page_size).map((row, i) => ({ row, id: String(start + i) }))
  return (
    <ProTable<(typeof rows)[number]>
      chrome="embedded"
      title="结果表格"
      ariaLabel="结果表格"
      defaultDensity="compact"
      totalLabel={(total) => `已返回 ${formatNumber(total)} 行`}
      minTableWidthClassName="min-w-full"
      columns={Object.keys(result.columns).map((key) => ({
        id: `field-${key}`,
        header: key,
        cell: ({ row }) => cell(row[key]),
        cellClassName: 'tabular-nums',
      }))}
      data={rows}
      getRowId={({ id }) => id}
      total={result.rows.length}
      pagination={
        result.rows.length > page_size || safePage > 1
          ? { page: safePage, pageSize: page_size, total: result.rows.length, onChange: setPage }
          : undefined
      }
    />
  )
}

type PreviewProps = {
  result: NodeResult
  display: Display
  personal: boolean
  grouped: boolean
  chart?: ChartConfig
  additiveColumns?: ReadonlySet<string>
  onCreateBranchFromSelection?: (selection: ChartBranchSelection) => void
}
function Preview({
  result,
  display,
  personal,
  grouped,
  chart,
  additiveColumns,
  onCreateBranchFromSelection,
}: PreviewProps) {
  const [drillPath, setDrillPath] = useState<ChartDrillCrumb[]>([])
  const [brushSelection, setBrushSelection] = useState<ChartBrushSelection | null>(null)
  const columns = Object.keys(result.columns)
  const selectionAllowed = canEnableChartSelection({
    suppressed: result.suppressed,
    protectedDisplay: Boolean(result.protected_display),
    schemaOnly: result.schema_only,
    personal,
  })
  const drillHierarchy = useMemo(
    () => (selectionAllowed ? readDrillHierarchy(chart, result.columns) : []),
    [chart, result.columns, selectionAllowed],
  )
  const drillView = useMemo(
    () =>
      computeDrillView({
        rows: result.rows,
        columns: result.columns,
        drillHierarchy,
        drillPath,
        isProtected: !selectionAllowed,
        truncated: result.truncated === true,
        totalRowCount: result.row_count ?? undefined,
        additiveColumns,
        measureFields: chart?.measures,
      }),
    [
      additiveColumns,
      chart?.measures,
      drillHierarchy,
      drillPath,
      result.columns,
      result.rows,
      result.row_count,
      result.truncated,
      selectionAllowed,
    ],
  )
  const effectiveRows = drillView.enabled ? drillView.filteredRows : result.rows
  const effectiveSelection = useMemo(
    () => (selectionAllowed ? buildEffectiveChartSelection(drillPath, brushSelection) : { predicates: [] }),
    [brushSelection, drillPath, selectionAllowed],
  )

  if (result.suppressed || result.protected_display)
    return (
      <div role="status" className="m-3 rounded-md bg-warning-soft p-3 text-warning-soft-foreground">
        <strong className="mr-3">—</strong>
        {protection(result)}。为防止反推，相关分组和总计一并隐藏。
      </div>
    )
  if (result.schema_only || personal)
    return (
      <div className="flex flex-wrap gap-1.5 p-3">
        {columns.map((k) => {
          const rawType = result.columns[k]
          const typeLabel = formatDataType(rawType) || rawType
          return (
            <span
              key={k}
              title={rawType ? `${k}（${rawType}）` : k}
              className="rounded-sm border border-separator/70 bg-surface-secondary px-2 py-0.5 font-mono text-xs break-all"
            >
              {k} · {typeLabel}
            </span>
          )
        })}
      </div>
    )
  if (!result.rows.length)
    return (
      <p role="status" className="py-6 text-center text-muted">
        无数据
      </p>
    )
  if (chart && !grouped)
    return (
      <p role="status" className="p-3">
        图表只能展示汇总结果。
      </p>
    )
  if (display === 'pivot')
    return (
      <div className="min-h-0 flex-1 overflow-auto p-2">
        <PivotTable result={result} grouped={grouped} />
      </div>
    )
  if (display === 'table' && chart?.chart_type !== 'table') return <ResultTable result={result} />
  const values = chart?.measures ?? columns.filter((c) => !result.dimensions.includes(c))
  if (!values.length) return <p className="p-3">请先添加汇总度量，或切换到表格查看。</p>
  const axis = drillView.enabled && drillView.activeField ? drillView.activeField : chart?.axis
  const dims =
    drillView.enabled && drillView.activeField
      ? [drillView.activeField]
      : axis
        ? [axis, ...result.dimensions.filter((d) => d !== axis)]
        : result.dimensions
  const type = chart?.chart_type ?? 'bar'
  if (type === 'table') {
    const selected = Object.fromEntries(
      [...dims, ...values].map((k) => {
        const column = result.columns[k]
        if (!column) throw new Error('汇总结果缺少已配置的列')
        return [k, column] as const
      }),
    )
    return <ResultTable result={{ ...result, columns: selected }} />
  }
  const labels = effectiveRows.map((r, i) => dims.map((d) => cell(r[d])).join(' · ') || `汇总 ${formatNumber(i + 1)}`)
  const chartTitle = chart?.title?.trim() || undefined
  const showLegend = chart?.show_legend !== false
  const titleOption = chartTitle
    ? { text: chartTitle, left: 'center', top: 2, textStyle: { fontSize: 13, fontWeight: 600 } }
    : undefined
  const legendTop = chartTitle ? 26 : 0
  const gridTop = (chartTitle ? 26 : 0) + (showLegend ? 36 : 16)
  const legend = { type: 'scroll', top: legendTop, show: showLegend, selectedMode: false } as const
  const chartTypeLabels: Record<string, string> = {
    bar: '柱状',
    line: '折线',
    pie: '饼',
    scatter: '散点',
    heatmap: '热力矩阵',
    funnel: '漏斗',
    boxplot: '箱线',
    kpi: '指标卡',
  }
  const ariaLabel = chartTitle
    ? `${chartTitle} · 汇总${chartTypeLabels[type] ?? '柱状'}图 · ${values.join('、')}`
    : `汇总${chartTypeLabels[type] ?? '柱状'}图 · ${values.join('、')}`
  // ECharts 绘制时会重写容器的无障碍名称，显式沿用加载前的名称。
  const aria = { enabled: true, label: { description: ariaLabel } }
  if (type === 'kpi') {
    const titleBanner = chartTitle ? (
      <div className="col-span-full text-xs font-semibold text-foreground">{chartTitle}</div>
    ) : null
    if (result.rows.length === 1) {
      const row = result.rows[0]
      const contextLabel = dims.length > 0 && row ? dims.map((d) => cell(row[d])).join(' · ') : '汇总结果'
      return (
        <div
          data-testid="chart-kpi-view"
          aria-label={ariaLabel}
          className="grid min-h-0 flex-1 grid-cols-1 content-start gap-3 overflow-y-auto p-3 sm:grid-cols-2 lg:grid-cols-4"
        >
          {titleBanner}
          {values.map((measure) => {
            const raw = row?.[measure]
            return (
              <KpiCard
                key={measure}
                label={measure}
                value={typeof raw === 'number' || typeof raw === 'string' ? raw : null}
                description={contextLabel}
              />
            )
          })}
        </div>
      )
    }
    if (values.length === 1 && result.rows.length <= 12) {
      const measure = values[0] ?? ''
      return (
        <div
          data-testid="chart-kpi-view"
          aria-label={ariaLabel}
          className="grid min-h-0 flex-1 grid-cols-1 content-start gap-3 overflow-y-auto p-3 sm:grid-cols-2 lg:grid-cols-4"
        >
          {titleBanner}
          {result.rows.map((row, index) => {
            const raw = row[measure]
            return (
              <KpiCard
                key={`${labels[index] ?? String(index)}-${String(index)}`}
                label={labels[index] ?? `分组 ${formatNumber(index + 1)}`}
                value={typeof raw === 'number' || typeof raw === 'string' ? raw : null}
                description={measure}
              />
            )
          })}
        </div>
      )
    }
    return (
      <div
        data-testid="chart-kpi-view"
        aria-label={ariaLabel}
        className="grid min-h-0 flex-1 grid-cols-1 content-start gap-3 overflow-y-auto p-3 sm:grid-cols-2 lg:grid-cols-4"
      >
        {titleBanner}
        {values.map((measure) => {
          const nums = result.rows
            .map((r) => r[measure])
            .filter((v): v is number => typeof v === 'number' && Number.isFinite(v))
          const sum = nums.length > 0 ? nums.reduce((acc, item) => acc + item, 0) : null
          const avg = sum !== null && nums.length > 0 ? sum / nums.length : null
          return (
            <KpiCard
              key={measure}
              label={`${measure}（合计）`}
              value={sum}
              description={
                avg !== null
                  ? `共 ${formatNumber(nums.length)} 项 · 均值 ${formatNumber(avg, { maximumFractionDigits: 2 })}`
                  : '暂无有效数值'
              }
            />
          )
        })}
      </div>
    )
  }
  if (type === 'pie') {
    const [name] = values
    if (!name || values.length !== 1) throw new Error('饼图只能展示一个度量')
    const data = labels.map((label, i) => ({ name: label, value: result.rows[i]?.[name] }))
    if (data.some((d) => typeof d.value !== 'number' || d.value < 0) || !data.some((d) => d.value))
      return (
        <p role="status" className="p-3">
          饼图需要非负数值且至少有一项大于零，请查看数据表。
        </p>
      )
    return (
      <div className="flex min-h-0 flex-1 p-2">
        <ResponsiveChart
          ariaLabel={ariaLabel}
          option={{
            aria,
            ...(titleOption ? { title: titleOption } : {}),
            tooltip: { trigger: 'item', renderMode: 'richText' },
            legend: { ...legend, data: labels },
            series: [
              {
                type,
                name,
                radius: '62%',
                center: ['50%', chartTitle ? '60%' : '56%'],
                data: data.map((d) => ({ name: d.name, value: Number(d.value) })),
              },
            ],
          }}
        />
      </div>
    )
  }
  if (type === 'scatter') {
    const [xMeasure, yMeasure] = values
    if (!xMeasure || !yMeasure) {
      return (
        <p role="status" className="p-3">
          散点图需要至少选择两个数值度量列（分别作为横轴与纵轴）。
        </p>
      )
    }
    const points = result.rows.flatMap((row, i) => {
      const x = row[xMeasure]
      const y = row[yMeasure]
      if (typeof x !== 'number' || !Number.isFinite(x) || typeof y !== 'number' || !Number.isFinite(y)) return []
      return [{ name: labels[i] ?? `分组 ${formatNumber(i + 1)}`, value: [x, y] as [number, number] }]
    })
    if (!points.length) {
      return (
        <p role="status" className="p-3">
          当前结果缺少有效的成对数值，无法绘制散点图。
        </p>
      )
    }
    return (
      <div className="flex min-h-0 flex-1 p-2">
        <ResponsiveChart
          extended
          ariaLabel={ariaLabel}
          option={{
            aria,
            ...(titleOption ? { title: titleOption } : {}),
            tooltip: { trigger: 'item', renderMode: 'richText' },
            legend: { ...legend, data: [`${xMeasure} / ${yMeasure}`] },
            grid: { top: gridTop, left: 56, right: 28, bottom: 40 },
            xAxis: { type: 'value', name: xMeasure, nameLocation: 'middle', nameGap: 24 },
            yAxis: { type: 'value', name: yMeasure },
            series: [
              {
                type: 'scatter',
                name: `${xMeasure} / ${yMeasure}`,
                symbolSize: 10,
                data: points,
              },
            ],
          }}
        />
      </div>
    )
  }
  if (type === 'heatmap') {
    const xDim = chart?.axis ?? result.dimensions[0]
    const yDim = chart?.secondary_axis ?? result.dimensions.find((d) => d !== xDim)
    const tokens = readChartThemeTokens()
    let xCategories: string[]
    let yCategories: string[]
    let cells: Array<[number, number, number]>
    let seriesName: string
    if (xDim && yDim) {
      const measure = values[0] ?? ''
      seriesName = measure
      const xSet: string[] = []
      const ySet: string[] = []
      const xIndex = new Map<string, number>()
      const yIndex = new Map<string, number>()
      cells = []
      for (const row of result.rows) {
        const xv = cell(row[xDim])
        const yv = cell(row[yDim])
        const mv = row[measure]
        if (typeof mv !== 'number' || !Number.isFinite(mv)) continue
        let xi = xIndex.get(xv)
        if (xi === undefined) {
          xi = xSet.length
          xSet.push(xv)
          xIndex.set(xv, xi)
        }
        let yi = yIndex.get(yv)
        if (yi === undefined) {
          yi = ySet.length
          ySet.push(yv)
          yIndex.set(yv, yi)
        }
        cells.push([xi, yi, mv])
      }
      xCategories = xSet
      yCategories = ySet
    } else {
      seriesName = '数值矩阵'
      xCategories = labels
      yCategories = values
      cells = []
      result.rows.forEach((row, xi) => {
        values.forEach((measure, yi) => {
          const mv = row[measure]
          if (typeof mv === 'number' && Number.isFinite(mv)) {
            cells.push([xi, yi, mv])
          }
        })
      })
    }
    if (!cells.length) {
      return (
        <p role="status" className="p-3">
          当前结果缺少有效数值，无法绘制热力矩阵图。
        </p>
      )
    }
    const numericVals = cells.map((c) => c[2])
    const minVal = Math.min(...numericVals)
    const maxVal = Math.max(...numericVals)
    return (
      <div className="flex min-h-0 flex-1 p-2">
        <ResponsiveChart
          extended
          ariaLabel={ariaLabel}
          option={{
            aria,
            ...(titleOption ? { title: titleOption } : {}),
            tooltip: { trigger: 'item', position: 'top', renderMode: 'richText' },
            grid: { top: chartTitle ? 36 : 20, left: 72, right: 24, bottom: 56 },
            xAxis: { type: 'category', data: xCategories, splitArea: { show: true }, axisLabel: { hideOverlap: true } },
            yAxis: { type: 'category', data: yCategories, splitArea: { show: true } },
            visualMap: {
              min: minVal,
              max: maxVal === minVal ? minVal + 1 : maxVal,
              calculable: true,
              orient: 'horizontal',
              left: 'center',
              bottom: 0,
              inRange: {
                color: [tokens.surfaceSecondary, tokens.palette[0] ?? tokens.chartAxis],
              },
            },
            series: [
              {
                type: 'heatmap',
                name: seriesName,
                data: cells,
                label: { show: cells.length <= 64 },
              },
            ],
          }}
        />
      </div>
    )
  }
  if (type === 'funnel') {
    const [name] = values
    if (!name || values.length !== 1) {
      return (
        <p role="status" className="p-3">
          漏斗图只能展示一个度量，请调整数值度量选择。
        </p>
      )
    }
    const data = labels.map((label, i) => ({ name: label, value: result.rows[i]?.[name] }))
    if (data.some((d) => typeof d.value !== 'number' || d.value < 0) || !data.some((d) => d.value)) {
      return (
        <p role="status" className="p-3">
          漏斗图需要非负数值且至少有一项大于零，请查看数据表。
        </p>
      )
    }
    return (
      <div className="flex min-h-0 flex-1 p-2">
        <ResponsiveChart
          extended
          ariaLabel={ariaLabel}
          option={{
            aria,
            ...(titleOption ? { title: titleOption } : {}),
            tooltip: { trigger: 'item', renderMode: 'richText' },
            legend: { ...legend, data: labels },
            series: [
              {
                type: 'funnel',
                name,
                left: '12%',
                width: '76%',
                top: gridTop,
                bottom: 16,
                sort: 'descending',
                gap: 2,
                data: data.map((d) => ({ name: d.name, value: Number(d.value) })),
              },
            ],
          }}
        />
      </div>
    )
  }
  if (type === 'boxplot') {
    const categories: string[] = []
    const boxData: Array<[number, number, number, number, number]> = []
    if (axis && result.rows.length > 1 && values.length === 1) {
      const measure = values[0] ?? ''
      const groupedNums = new Map<string, number[]>()
      for (const row of result.rows) {
        const key = cell(row[axis])
        const mv = row[measure]
        if (typeof mv !== 'number' || !Number.isFinite(mv)) continue
        const bucket = groupedNums.get(key) ?? []
        bucket.push(mv)
        groupedNums.set(key, bucket)
      }
      if (groupedNums.size > 0 && [...groupedNums.values()].some((arr) => arr.length > 1)) {
        for (const [cat, nums] of groupedNums) {
          const summary = computeFiveNumberSummary(nums)
          if (summary) {
            categories.push(cat)
            boxData.push(summary)
          }
        }
      }
    }
    if (boxData.length === 0) {
      for (const measure of values) {
        const nums = result.rows
          .map((row) => row[measure])
          .filter((v): v is number => typeof v === 'number' && Number.isFinite(v))
        const summary = computeFiveNumberSummary(nums)
        if (summary) {
          categories.push(measure)
          boxData.push(summary)
        }
      }
    }
    if (!boxData.length) {
      return (
        <p role="status" className="p-3">
          当前结果缺少有效数值，无法计算箱线图分位数。
        </p>
      )
    }
    return (
      <div className="flex min-h-0 flex-1 p-2">
        <ResponsiveChart
          extended
          ariaLabel={ariaLabel}
          option={{
            aria,
            ...(titleOption ? { title: titleOption } : {}),
            tooltip: { trigger: 'item', renderMode: 'richText' },
            legend: { ...legend, data: ['分布统计'] },
            grid: { top: gridTop, left: 56, right: 24, bottom: 32 },
            xAxis: { type: 'category', data: categories, axisLabel: { hideOverlap: true } },
            yAxis: { type: 'value' },
            series: [
              {
                type: 'boxplot',
                name: '分布统计',
                data: boxData,
              },
            ],
          }}
        />
      </div>
    )
  }
  const cartesianType: 'bar' | 'line' = type === 'line' ? 'line' : 'bar'
  const primaryDim = dims[0] ?? null
  const enableCartesianBrush = selectionAllowed && Boolean(primaryDim) && effectiveRows.length > 0
  const orderedDimValues =
    drillView.enabled && drillView.rowDrillKeys.length === effectiveRows.length
      ? drillView.rowDrillKeys
      : primaryDim
        ? effectiveRows.map((r) => r[primaryDim])
        : []
  const cartesianLabels = drillView.enabled && drillView.rowDisplayLabels ? drillView.rowDisplayLabels : labels
  const handleCartesianBrush = (params: unknown) => {
    if (!enableCartesianBrush || !primaryDim) return
    const selectedVals = extractBrushedValuesFromEvent(params, orderedDimValues)
    if (selectedVals.length === 0) {
      setBrushSelection(null)
      return
    }
    setBrushSelection({ field: primaryDim, values: selectedVals })
  }
  const handleCartesianClick = (params: ECElementEvent) => {
    if (!selectionAllowed || !drillView.enabled || !drillView.canDrillDown || !drillView.activeField) return
    const activeField = drillView.activeField
    const idx = typeof params.dataIndex === 'number' ? params.dataIndex : -1
    const clickedVal =
      (idx >= 0 ? drillView.rowDrillKeys[idx] : undefined) ??
      (idx >= 0 ? effectiveRows[idx]?.[activeField] : undefined) ??
      (params.name ? params.name : null)
    if (clickedVal !== null && clickedVal !== '') {
      setDrillPath((prev) => [...prev, { field: activeField, value: clickedVal }])
      setBrushSelection(null)
    }
  }
  return (
    <div className="flex min-h-0 flex-1 flex-col gap-2 p-2">
      {drillView.enabled ? (
        <div
          aria-label="画布图表多层级下钻导航"
          data-testid="canvas-chart-drill-breadcrumbs"
          className="flex shrink-0 flex-wrap items-center gap-1 rounded-md border border-separator bg-surface-secondary px-2 py-1 text-[11px]"
        >
          <Layers className="size-3 shrink-0 text-accent" aria-hidden="true" />
          <span className="text-muted">层级：</span>
          {drillView.breadcrumbs.map((crumb, idx) => {
            const isCurrent = idx === drillView.breadcrumbs.length - 1
            return (
              <span key={`${crumb.label}-${String(crumb.depth)}`} className="inline-flex items-center gap-1">
                {idx > 0 ? <ChevronRight className="size-3 text-muted" aria-hidden="true" /> : null}
                <Button
                  type="button"
                  size="sm"
                  variant={isCurrent ? 'secondary' : 'ghost'}
                  isDisabled={isCurrent}
                  className="h-5 min-w-0 px-1.5 text-[11px]"
                  onPress={() => {
                    setDrillPath((prev) => prev.slice(0, crumb.depth))
                    setBrushSelection(null)
                  }}
                >
                  {crumb.label}
                </Button>
              </span>
            )
          })}
          {drillView.canDrillDown ? (
            <span className="ms-auto text-[11px] text-muted">
              点击数据项下钻至「{drillHierarchy[drillView.depth + 1]}」
            </span>
          ) : (
            <span className="ms-auto text-[11px] text-muted">已达最细层级</span>
          )}
        </div>
      ) : null}

      {drillView.enabled && drillView.drillNotice ? (
        <div
          role="note"
          data-testid="canvas-chart-drill-notice"
          className={`flex shrink-0 items-start gap-1.5 rounded-md border px-2.5 py-1.5 text-[11px] leading-snug ${
            drillView.isPreviewTruncated || drillView.aggregationMode === 'preserved_rows'
              ? 'border-warning-border bg-warning-soft text-warning-soft-foreground'
              : 'border-separator bg-surface-secondary text-muted'
          }`}
        >
          {drillView.isPreviewTruncated || drillView.aggregationMode === 'preserved_rows' ? (
            <AlertTriangle className="mt-0.5 size-3.5 shrink-0" aria-hidden="true" />
          ) : null}
          <span>{drillView.drillNotice}</span>
        </div>
      ) : null}

      {selectionAllowed && effectiveSelection.predicates.length > 0 ? (
        <div
          role="status"
          data-testid="canvas-chart-brush-bar"
          className="flex shrink-0 flex-wrap items-center justify-between gap-1.5 rounded-md border border-accent-border bg-accent-soft px-2.5 py-1 text-[11px] text-accent-soft-foreground"
        >
          <span>
            当前选区（含完整父路径）：
            <strong>{formatSelectionPredicatesSummary(effectiveSelection.predicates)}</strong>
          </span>
          <div className="flex items-center gap-1.5">
            {onCreateBranchFromSelection ? (
              <Button
                type="button"
                size="sm"
                variant="primary"
                data-testid="canvas-chart-create-branch-btn"
                className="h-6 px-2 text-[11px]"
                onPress={() => {
                  onCreateBranchFromSelection(effectiveSelection)
                  setBrushSelection(null)
                }}
              >
                <GitBranch className="size-3" aria-hidden="true" />
                <span>基于选区创建分析分支</span>
              </Button>
            ) : null}
            <Button
              type="button"
              size="sm"
              variant="outline"
              className="h-6 px-1.5 text-[11px]"
              onPress={() => {
                if (brushSelection) {
                  setBrushSelection(null)
                } else {
                  setDrillPath([])
                }
              }}
            >
              <X className="size-3" aria-hidden="true" />
              <span>{brushSelection ? '清除框选' : '重置下钻'}</span>
            </Button>
          </div>
        </div>
      ) : null}

      <ResponsiveChart
        ariaLabel={ariaLabel}
        onItemClick={drillView.enabled && drillView.canDrillDown ? handleCartesianClick : undefined}
        onBrushEnd={enableCartesianBrush ? handleCartesianBrush : undefined}
        onBrushSelected={enableCartesianBrush ? handleCartesianBrush : undefined}
        option={{
          aria,
          ...(titleOption ? { title: titleOption } : {}),
          ...buildChartBrushConfig(enableCartesianBrush),
          tooltip: { trigger: 'axis', renderMode: 'richText' },
          legend: { ...legend, data: values },
          grid: { top: gridTop, left: 48, right: 24, bottom: 32 },
          xAxis: { type: 'category', data: cartesianLabels, axisLabel: { hideOverlap: true } },
          yAxis: { type: 'value' },
          series: values.map((name) => ({
            type: cartesianType,
            name,
            ...(chart?.stacked ? { stack: 'total' } : {}),
            ...(cartesianType === 'line' && chart?.smooth ? { smooth: true } : {}),
            data: effectiveRows.map((r) => {
              const v = r[name]
              return typeof v === 'number' ? v : '-'
            }),
          })),
        }}
      />
    </div>
  )
}

function Quality({ result }: { result: PortResult }) {
  const total = result.rows.length
  return (
    <div className="grid gap-1.5 p-3 text-xs tabular-nums">
      <p className="text-muted">仅统计本次返回的可见行，空值不含空字符串。</p>
      <div className="grid gap-1">
        {Object.keys(result.columns).map((name) => {
          const missing = result.rows.reduce((sum, row) => sum + (row[name] == null ? 1 : 0), 0)
          const ratio = total > 0 ? Math.round((missing / total) * 100) : 0
          return (
            <div
              key={name}
              className="grid grid-cols-[minmax(0,1fr)_84px_auto] items-center gap-3 border-b border-separator/70 py-1.5"
            >
              <span className="truncate font-mono text-foreground" title={name}>
                {name}
              </span>
              <div className="h-1.5 overflow-hidden rounded-full bg-surface-secondary" aria-hidden>
                <div
                  className={`h-full rounded-full ${missing > 0 ? 'bg-warning' : 'bg-success'}`}
                  style={{ width: `${String(missing > 0 ? Math.max(8, ratio) : 100)}%` }}
                />
              </div>
              <span className="text-end text-muted">
                空值 {formatNumber(missing)} / {formatNumber(total)}
              </span>
            </div>
          )
        })}
      </div>
    </div>
  )
}

export function RunProgressList({
  progress,
  nodeNames,
  locateNode,
}: {
  progress: NodeStatus[]
  nodeNames?: ReadonlyMap<string, string>
  locateNode?: (nodeId: string) => void
}) {
  if (!progress.length) return null
  const maxMs = Math.max(1, ...progress.map((item) => item.duration_ms))
  return (
    <div className="mt-2 grid gap-1 border-t border-separator/70 pt-2">
      <p className="text-xs font-medium text-muted">本次运行节点耗时</p>
      {progress.map((item) => {
        const name = nodeNames?.get(item.node_id) ?? item.node_id
        const label =
          item.error_code === 'ANALYSIS_TIMEOUT'
            ? '超时'
            : item.error_code === 'ANALYSIS_LIMIT'
              ? '超限'
              : item.error_code === 'ANALYSIS_ISOLATION'
                ? '隔离异常'
                : stateLabels[item.state]
        const barWidth = Math.max(6, Math.round((item.duration_ms / maxMs) * 100))
        return (
          <div
            key={item.node_id}
            className="grid grid-cols-[minmax(0,1fr)_72px_92px_auto] items-center gap-2 rounded-sm px-1.5 py-1 text-xs tabular-nums hover:bg-surface-secondary/70"
          >
            <span className="truncate font-medium text-foreground" title={name}>
              {name}
            </span>
            <span
              className={
                item.state === 'failed'
                  ? 'font-medium text-danger'
                  : item.state === 'succeeded'
                    ? 'text-success'
                    : 'text-muted'
              }
            >
              {label}
            </span>
            <div className="flex items-center gap-1.5">
              <div className="h-1.5 flex-1 overflow-hidden rounded-full bg-surface-secondary" aria-hidden>
                <div
                  className={`h-full rounded-full ${item.state === 'failed' ? 'bg-danger' : 'bg-accent'}`}
                  style={{ width: `${String(barWidth)}%` }}
                />
              </div>
              <span className="shrink-0 text-muted">{formatNumber(item.duration_ms)}ms</span>
            </div>
            {locateNode ? (
              <Button
                size="sm"
                variant="ghost"
                className="h-6 gap-1 px-1.5 text-xs"
                aria-label={`回到计算步骤 · 定位${name}`}
                onPress={() => {
                  locateNode(item.node_id)
                }}
              >
                <Crosshair size={12} aria-hidden />
                <span className="hidden sm:inline">回到计算步骤</span>
              </Button>
            ) : (
              <span />
            )}
          </div>
        )
      })}
    </div>
  )
}

export function resolveDisplayControls({
  node,
  input,
  personal,
  grouped,
  result,
  requested,
}: {
  node?: Step
  input?: boolean
  personal: boolean
  grouped: boolean
  result?: PortResult
  requested: Display
}) {
  const chart = !input && node?.type === 'chart' ? node.config : undefined
  const switchable = !input && (node?.type === 'aggregate' || node?.type === 'output') && !personal
  const hidden = result?.suppressed || !!result?.protected_display
  const visible = result && !hidden && !personal && !result.schema_only && (!chart || grouped) ? result : undefined
  const issue = switchable && result && !hidden ? pivotIssue(result, grouped) : undefined
  const display: Display = requested === 'pivot' && (!result || issue) ? 'table' : requested
  const canToggleChartTable = Boolean(
    chart &&
    chart.chart_type !== 'table' &&
    grouped &&
    !personal &&
    result &&
    !result.schema_only &&
    !hidden &&
    result.rows.length,
  )
  return { chart, switchable, hidden, visible, issue, display, canToggleChartTable }
}

export function defaultDisplayForNode(node?: Step, input?: boolean): Display {
  if (!input && node?.type === 'chart') return 'chart'
  if (!input && node && 'display' in node.config) return node.config.display ?? 'table'
  return 'table'
}

const EVALUATION_OPERATOR_LABELS: Record<string, string> = {
  ml_cluster: 'K-Means 聚类分群',
  ml_supervised: '受控分类/回归模型',
  anomaly_detect: '异常检测',
  ts_forecast: '时间序列预测',
  association_rules: '关联规则挖掘',
  cohort_retention: '留存队列分析',
  hypothesis_test: '假设检验',
  anova_test: '单因素方差分析（ANOVA）',
  weighted_stats: '抽样加权统计',
  crosstab_analysis: '问卷交叉分析',
}

interface EvaluationMetricDef {
  key: string
  label: string
  format?: 'number' | 'percent' | 'boolean' | 'text'
  digits?: number
}

const EVALUATION_METRIC_DEFS: readonly EvaluationMetricDef[] = [
  { key: 'silhouette_score', label: '轮廓系数', format: 'number', digits: 4 },
  { key: 'r2', label: '决定系数 R²', format: 'number', digits: 4 },
  { key: 'accuracy', label: '准确率', format: 'percent', digits: 2 },
  { key: 'precision', label: '精确率', format: 'percent', digits: 2 },
  { key: 'recall', label: '召回率', format: 'percent', digits: 2 },
  { key: 'f1', label: 'F1 分数', format: 'percent', digits: 2 },
  { key: 'rmse', label: '均方根误差 RMSE', format: 'number', digits: 4 },
  { key: 'mae', label: '平均绝对误差 MAE', format: 'number', digits: 4 },
  { key: 'backtest_rmse', label: '回测 RMSE', format: 'number', digits: 4 },
  { key: 'backtest_mae', label: '回测 MAE', format: 'number', digits: 4 },
  { key: 'backtest_mape', label: '回测 MAPE', format: 'percent', digits: 2 },
  { key: 'anomaly_count', label: '异常条数', format: 'number', digits: 0 },
  { key: 'anomaly_ratio', label: '异常占比', format: 'percent', digits: 2 },
  { key: 'rule_count', label: '挖掘规则数', format: 'number', digits: 0 },
  { key: 'transaction_count', label: '有效事务数', format: 'number', digits: 0 },
  { key: 'frequent_item_count', label: '高频项数', format: 'number', digits: 0 },
  { key: 'frequent_pair_count', label: '高频项对数', format: 'number', digits: 0 },
  { key: 'k', label: '聚类簇数 k', format: 'number', digits: 0 },
  { key: 'n_samples', label: '有效样本量', format: 'number', digits: 0 },
  { key: 'train_size', label: '训练集样本', format: 'number', digits: 0 },
  { key: 'test_size', label: '留出测试集', format: 'number', digits: 0 },
  { key: 'valid_rows', label: '有效检测行', format: 'number', digits: 0 },
  { key: 'total_rows', label: '总行数', format: 'number', digits: 0 },
  { key: 'horizon', label: '预测步长（期）', format: 'number', digits: 0 },
  { key: 'confidence_level', label: '预测区间置信水平', format: 'percent', digits: 1 },
  { key: 'history_points', label: '历史样本点', format: 'number', digits: 0 },
  { key: 'backtest_points', label: '回测样本点', format: 'number', digits: 0 },
  { key: 'inertia', label: '簇内误差平方和', format: 'number', digits: 2 },
  { key: 'iterations', label: '迭代轮数', format: 'number', digits: 0 },
  { key: 'converged', label: '收敛状态', format: 'boolean' },
  { key: 'threshold', label: '判定阈值', format: 'number', digits: 2 },
  { key: 'p_value', label: 'p 值', format: 'number', digits: 6 },
  { key: 'statistic', label: '检验统计量', format: 'number', digits: 4 },
  { key: 'f_statistic', label: 'F 统计量', format: 'number', digits: 4 },
  { key: 'chi2', label: '卡方统计量 χ²', format: 'number', digits: 4 },
  { key: 'df', label: '自由度', format: 'number', digits: 2 },
  { key: 'effect_size', label: '效应量', format: 'number', digits: 4 },
  { key: 'eta_squared', label: '效应量 η²', format: 'number', digits: 4 },
  { key: 'alpha', label: '显著性水平 α', format: 'number', digits: 3 },
  { key: 'cohort_count', label: '有效队列数', format: 'number', digits: 0 },
  { key: 'min_cohort_size', label: '最小队列规模', format: 'number', digits: 0 },
  { key: 'group_count', label: '分组数量', format: 'number', digits: 0 },
  { key: 'min_group_size', label: '最小组样本量', format: 'number', digits: 0 },
  { key: 'min_effective_n', label: '最小 Kish 有效样本量', format: 'number', digits: 2 },
  { key: 'effective_n', label: 'Kish 有效样本量', format: 'number', digits: 2 },
]

function formatEvaluationMetric(def: EvaluationMetricDef, raw: unknown): string {
  if (raw === null || raw === undefined) return EMPTY_DISPLAY
  if (def.format === 'boolean') return raw === true ? '已收敛' : '未完全收敛'
  if (typeof raw === 'number' && Number.isFinite(raw)) {
    if (def.format === 'percent') {
      return formatPercent(raw, { maximumFractionDigits: def.digits ?? 2 })
    }
    return formatNumber(raw, { maximumFractionDigits: def.digits ?? 4 })
  }
  if (typeof raw === 'string') return raw
  return EMPTY_DISPLAY
}

export function NodeEvaluationCard({
  evaluation,
  defaultExpanded = true,
}: {
  evaluation: NonNullable<NodeResultEvaluation>
  defaultExpanded?: boolean
}) {
  const [expanded, setExpanded] = useState(defaultExpanded)
  const operator = typeof evaluation.operator === 'string' ? evaluation.operator : ''
  const taskKind = typeof evaluation.task_kind === 'string' ? evaluation.task_kind : ''
  const operatorLabel =
    operator === 'ml_supervised'
      ? taskKind === 'binary_classification'
        ? '受控二分类模型'
        : '受控回归模型'
      : (EVALUATION_OPERATOR_LABELS[operator] ?? '高级分析模型')
  const limitationsFromList = Array.isArray(evaluation.limitations)
    ? evaluation.limitations
        .filter((item): item is string => typeof item === 'string' && item.trim().length > 0)
        .join('；')
    : ''
  const limitationNotice =
    typeof evaluation.limitation_notice === 'string' && evaluation.limitation_notice.trim()
      ? evaluation.limitation_notice.trim()
      : limitationsFromList || '模型与统计结果仅反映当前样本规律，不代表绝对事实或因果关系，请结合业务复核。'

  const metricItems = EVALUATION_METRIC_DEFS.flatMap((def) => {
    if (!Object.hasOwn(evaluation, def.key)) return []
    const val = evaluation[def.key]
    if (val === undefined) return []
    return [{ key: def.key, label: def.label, display: formatEvaluationMetric(def, val) }]
  })

  const clusterSizes =
    evaluation.cluster_sizes && typeof evaluation.cluster_sizes === 'object' && !Array.isArray(evaluation.cluster_sizes)
      ? Object.entries(evaluation.cluster_sizes as Record<string, unknown>).filter(
          (entry): entry is [string, number] => typeof entry[1] === 'number',
        )
      : []

  const featureImportance =
    evaluation.feature_importance &&
    typeof evaluation.feature_importance === 'object' &&
    !Array.isArray(evaluation.feature_importance)
      ? Object.entries(evaluation.feature_importance as Record<string, unknown>)
          .filter((entry): entry is [string, number] => typeof entry[1] === 'number' && Number.isFinite(entry[1]))
          .sort((a, b) => Math.abs(b[1]) - Math.abs(a[1]))
          .slice(0, 6)
      : []

  return (
    <section
      aria-label="模型评估与方法局限"
      data-testid="node-evaluation-card"
      className="flex shrink-0 flex-col gap-2 border-b border-separator bg-surface-secondary/50 px-3 py-2 text-xs"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex min-w-0 flex-wrap items-center gap-1.5">
          <Gauge className="size-3.5 shrink-0 text-accent" aria-hidden="true" />
          <span className="font-semibold text-foreground">模型评估与方法局限</span>
          <Chip size="sm" variant="soft" color="accent">
            {operatorLabel}
          </Chip>
          {!expanded &&
            metricItems.slice(0, 3).map((item) => (
              <Chip key={item.key} size="sm" variant="soft" className="tabular-nums">
                {item.label}：{item.display}
              </Chip>
            ))}
        </div>
        <Button
          size="sm"
          variant="ghost"
          className="h-6 gap-1 px-1.5 text-xs"
          aria-expanded={expanded}
          onPress={() => {
            setExpanded((prev) => !prev)
          }}
        >
          {expanded ? <ChevronUp size={13} aria-hidden /> : <ChevronDown size={13} aria-hidden />}
          <span>{expanded ? '收起评估' : '展开评估'}</span>
        </Button>
      </div>

      {expanded && (
        <div className="grid gap-2">
          {metricItems.length > 0 && (
            <div className="grid grid-cols-2 gap-1.5 sm:grid-cols-4 lg:grid-cols-6">
              {metricItems.map((item) => (
                <div
                  key={item.key}
                  className="rounded-md border border-separator/80 bg-surface px-2.5 py-1.5"
                  data-testid={`eval-metric-${item.key}`}
                >
                  <div className="truncate text-[11px] text-muted" title={item.label}>
                    {item.label}
                  </div>
                  <div className="mt-0.5 truncate text-xs font-semibold text-foreground tabular-nums">
                    {item.display}
                  </div>
                </div>
              ))}
            </div>
          )}

          {clusterSizes.length > 0 && (
            <div className="flex flex-wrap items-center gap-1.5 text-[11px] text-muted">
              <span>各簇样本分布：</span>
              {clusterSizes.map(([clusterKey, count]) => (
                <Chip key={clusterKey} size="sm" variant="soft" className="tabular-nums">
                  簇 {clusterKey}：{formatNumber(count)} 条
                </Chip>
              ))}
            </div>
          )}

          {featureImportance.length > 0 && (
            <div className="flex flex-wrap items-center gap-1.5 text-[11px] text-muted">
              <span>置换特征重要性：</span>
              {featureImportance.map(([feat, score]) => (
                <Chip key={feat} size="sm" variant="soft" className="font-mono tabular-nums">
                  {feat}：{formatNumber(score, { maximumFractionDigits: 4 })}
                </Chip>
              ))}
            </div>
          )}
        </div>
      )}

      <div
        role="note"
        data-testid="evaluation-limitation-notice"
        className="flex items-start gap-2 rounded-md border border-warning-border bg-warning-soft px-2.5 py-1.5 text-[11px] leading-relaxed text-warning-soft-foreground"
      >
        <AlertTriangle className="mt-0.5 size-3.5 shrink-0" aria-hidden="true" />
        <div className="min-w-0 flex-1">
          <span className="font-semibold">预测与方法局限：</span>
          <span>{limitationNotice}</span>
        </div>
      </div>
    </section>
  )
}

export function ResultPanel({
  node,
  label,
  result,
  personal,
  grouped,
  run,
  disabled,
  candidate,
  hint,
  input,
  status,
  allProgress,
  nodeNames,
  locateNode,
  stale,
  waiting,
  failure,
  hideHeader = false,
  embeddedHeader = false,
  view: controlledView,
  onViewChange,
  display: controlledDisplay,
  onDisplayChange,
  diffContext,
  inspectDiffApi,
  additiveColumns,
  onCreateBranchFromSelection,
}: {
  node?: Step
  label?: string
  result?: PortResultWithEvidence
  input?: boolean
  status?: NodeStatus
  allProgress?: NodeStatus[]
  nodeNames?: ReadonlyMap<string, string>
  locateNode?: (nodeId: string) => void
  stale?: boolean
  waiting?: boolean
  failure?: 'failed' | 'cancelled'
  personal: boolean
  grouped: boolean
  run: () => void
  disabled: boolean
  candidate?: boolean
  hint?: string
  hideHeader?: boolean
  embeddedHeader?: boolean
  view?: ResultView
  onViewChange?: (next: ResultView) => void
  display?: Display
  onDisplayChange?: (next: Display) => void
  diffContext?: NodeDiffPanelContext
  inspectDiffApi?: InspectNodeDiffFn
  additiveColumns?: ReadonlySet<string>
  onCreateBranchFromSelection?: (selection: ChartBranchSelection) => void
}) {
  const [internalView, setInternalView] = useState<ResultView>('数据')
  const [internalDisplay, setInternalDisplay] = useState<Display>(() => defaultDisplayForNode(node, input))

  const view = controlledView ?? internalView
  const setView = onViewChange ?? setInternalView
  const requested = controlledDisplay ?? internalDisplay
  const setDisplay = onDisplayChange ?? setInternalDisplay

  const { chart, switchable, hidden, visible, issue, display, canToggleChartTable } = resolveDisplayControls({
    node,
    input,
    personal,
    grouped,
    result,
    requested,
  })

  const message = stale
    ? '结果已过期，配置或上游已更改，请重新运行。'
    : status?.state === 'failed' || failure === 'failed'
      ? status?.error_code === 'ANALYSIS_TIMEOUT'
        ? '运行超时，请缩小范围后重试。'
        : status?.error_code === 'ANALYSIS_LIMIT'
          ? '超出分析资源限制，请减少输入列或缩小计算范围后重试。'
          : status?.error_code === 'ANALYSIS_ISOLATION'
            ? '无法建立分析隔离执行环境，请联系管理员检查运行环境。'
            : '运行失败，请检查节点配置后重试。'
      : failure === 'cancelled'
        ? '运行已取消。'
        : waiting
          ? '正在等待端口结果…'
          : undefined
  const state = status ? stateLabels[status.state] : undefined
  const nodeEvidence = extractNodeEvidence(result)
  const evaluation =
    result?.evaluation && typeof result.evaluation === 'object' && Object.keys(result.evaluation).length > 0
      ? result.evaluation
      : null
  const cacheHit = Boolean(result?.cache_hit && !stale && !message)

  const renderContent = () => {
    if (view === '数据') {
      const showSchemaNotice = Boolean(result?.schema_only && !personal && !hidden && !message)
      const showIssueNotice = Boolean(issue && !result?.suppressed && (result?.schema_only || result?.rows.length))
      return (
        <div className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden">
          {(hint || personal || showSchemaNotice || showIssueNotice) && (
            <div className="flex shrink-0 flex-wrap items-center gap-x-3 gap-y-1 border-b border-separator/60 bg-surface-secondary/40 px-3 py-1.5 text-xs text-muted">
              {hint && <span role="status">{hint}</span>}
              {personal && <span>涉人数据汇总前仅显示列名和类型。</span>}
              {showSchemaNotice && <span>当前仅有列结构，运行后可查看数据。</span>}
              {showIssueNotice && <span role="status">{issue}</span>}
            </div>
          )}
          {!message && !stale && nodeEvidence && (
            <NodeEvidencePanel evidence={nodeEvidence} displayedRows={result?.rows.length} compact />
          )}
          {!message && !stale && evaluation && <NodeEvaluationCard evaluation={evaluation} />}
          {message ? (
            <p role="status" className="m-auto px-3 py-4 text-center text-muted">
              {message}
            </p>
          ) : result ? (
            <Preview
              result={result}
              display={display}
              personal={personal}
              grouped={grouped}
              chart={chart}
              additiveColumns={additiveColumns}
              onCreateBranchFromSelection={onCreateBranchFromSelection}
            />
          ) : (
            <p className="m-auto px-3 py-5 text-center text-muted">
              {node ? '结构待确定，请检查节点配置和上游连线。' : '选择一个节点查看列结构和运行结果。'}
            </p>
          )}
        </div>
      )
    }

    if (view === '结构') {
      return (
        <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain">
          {hidden ? (
            <p className="p-3">— 当前结果已受保护。</p>
          ) : result ? (
            <Preview result={{ ...result, schema_only: true }} display="table" personal={personal} grouped={grouped} />
          ) : (
            <p className="p-3 text-muted">结构待确定，请检查节点配置和上游连线。</p>
          )}
        </div>
      )
    }

    if (view === '质量') {
      return (
        <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain">
          {message ? (
            <p className="p-3 text-muted">{message}</p>
          ) : visible?.rows.length ? (
            <Quality result={visible} />
          ) : (
            <p className="p-3 text-muted">
              {hidden || personal ? '受保护数据不提供质量统计。' : '暂无可统计的可见行。'}
            </p>
          )}
        </div>
      )
    }

    if (view === '差异核查') {
      return diffContext ? (
        <NodeDiffPanel context={diffContext} inspectApi={inspectDiffApi} />
      ) : (
        <p className="p-3 text-xs text-muted">
          {node && isSource(node)
            ? '数据源节点无前置行变更，请选择下游清洗、去重、筛选、标准化或关联节点核查逐行差异。'
            : '当前节点暂未就绪或缺少运行权限，无法发起逐行差异核查。'}
        </p>
      )
    }

    return (
      <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain p-3 text-sm tabular-nums">
        {/* 仅呈现已知状态与耗时，不输出异常原文、配置、标识或数据行。 */}
        <p>{message ?? state ?? (visible ? '已收到端口结果' : '暂无运行记录')}</p>
        {status && !stale && (
          <p className="mt-1 text-xs text-muted">
            节点状态 · {state} · 耗时 {formatNumber(status.duration_ms)} 毫秒
            {cacheHit ? ' · 增量缓存命中' : ''}
          </p>
        )}
        {!status && cacheHit && <p className="mt-1 text-xs text-success-soft-foreground">缓存状态 · 增量缓存命中</p>}
        {allProgress && allProgress.length > 0 && !stale && (
          <RunProgressList progress={allProgress} nodeNames={nodeNames} locateNode={locateNode} />
        )}
        {!stale && nodeEvidence && <NodeEvidencePanel evidence={nodeEvidence} displayedRows={result?.rows.length} />}
        {!stale && evaluation && (
          <div className="mt-2 overflow-hidden rounded-md border border-separator">
            <NodeEvaluationCard evaluation={evaluation} />
          </div>
        )}
      </div>
    )
  }

  if (embeddedHeader) {
    return <div className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden text-sm">{renderContent()}</div>
  }

  return (
    <Tabs
      className="flex min-h-0 min-w-0 flex-1 flex-col gap-0 text-sm"
      selectedKey={view}
      onSelectionChange={(id) => {
        setView(String(id) as ResultView)
      }}
    >
      <div className="flex min-w-0 shrink-0 flex-wrap items-center gap-x-2 gap-y-1 border-b border-separator px-3 py-1.5">
        <Tabs.ListContainer className="max-w-full">
          <Tabs.List aria-label="结果视图">
            {RESULT_VIEWS.map((tab) => (
              <Tabs.Tab key={tab} id={tab} className="text-xs">
                {tab}
                <Tabs.Indicator />
              </Tabs.Tab>
            ))}
          </Tabs.List>
        </Tabs.ListContainer>
        {!hideHeader && (
          <h2 className="me-auto min-w-0 text-xs font-semibold wrap-anywhere">
            {label ? label + ' · ' : ''}
            {input ? '输入来源' : '节点结果'}
          </h2>
        )}
        {hideHeader && <span className="me-auto" />}
        {!hideHeader && visible && !message && view !== '日志' && (visible.row_count != null || visible.truncated) && (
          <span className="text-xs text-muted tabular-nums">{rowSummary(visible)}</span>
        )}
        {!hideHeader && cacheHit && (
          <Chip
            size="sm"
            variant="soft"
            color="success"
            data-testid="node-cache-hit-badge"
            className="gap-1 whitespace-nowrap"
          >
            <Zap size={11} aria-hidden />
            增量缓存命中
          </Chip>
        )}
        {view === '数据' && canToggleChartTable && (
          <Button
            size="sm"
            variant="secondary"
            onPress={() => {
              setDisplay(display === 'chart' ? 'table' : 'chart')
            }}
          >
            {display === 'chart' ? '查看数据表' : '返回图表'}
          </Button>
        )}
        {!hideHeader && candidate && (
          <span role="status" className="rounded-sm bg-accent-soft px-2 py-0.5 text-xs text-accent-soft-foreground">
            候选预览 · 尚未正式保存
          </span>
        )}
        {view === '数据' && switchable && (
          <div className="flex flex-wrap gap-1">
            {(['table', 'chart', 'pivot'] as const).map((mode) => (
              <Button
                key={mode}
                size="sm"
                variant={display === mode ? 'secondary' : 'ghost'}
                aria-pressed={display === mode}
                isDisabled={mode === 'pivot' && (!result || !!issue)}
                onPress={() => {
                  setDisplay(mode)
                }}
              >
                {modes[mode]}
              </Button>
            ))}
          </div>
        )}
        {!hideHeader && node && (
          <Button size="sm" variant="outline" isDisabled={disabled} onPress={run}>
            {input ? '预览上游端口' : '预览节点'}
          </Button>
        )}
      </div>
      <div className="flex min-h-0 flex-1 flex-col overflow-hidden">{renderContent()}</div>
    </Tabs>
  )
}
