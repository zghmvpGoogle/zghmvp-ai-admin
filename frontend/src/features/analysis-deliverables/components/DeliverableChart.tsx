import { useEffect, useMemo, useRef, useState } from 'react'

import type { JsonValue, Scalar } from '@/api/generated/model'
import { Chart } from '@/components/charts/Chart'
import {
  observeDocumentThemeChange,
  readChartThemeTokens,
  type ChartThemeTokens,
} from '@/components/charts/chart-theme'
import type { ECElementEvent } from '@/components/charts/echarts-runtime'
import {
  buildDeliverableChartOption,
  EXTENDED_CHART_TYPES,
  extractLinkageFromChartClick,
  type DeliverableChartType,
  type DeliverableColumns,
  type DeliverableRow,
} from '@/features/analysis-deliverables/utils/chart-builder'

let extendedRegistered = false
let extendedRegisterPromise: Promise<void> | null = null

function ensureExtendedEChartsRegistered(): Promise<void> {
  if (extendedRegistered) {
    return Promise.resolve()
  }
  extendedRegisterPromise ??= Promise.all([
    import('echarts/core'),
    import('echarts/charts'),
    import('echarts/components'),
  ])
    .then(([core, charts, components]) => {
      core.use([
        charts.ScatterChart,
        charts.HeatmapChart,
        charts.FunnelChart,
        charts.BoxplotChart,
        components.VisualMapComponent,
      ])
      extendedRegistered = true
    })
    .catch((err: unknown) => {
      extendedRegisterPromise = null
      throw err
    })
  return extendedRegisterPromise
}

export interface DeliverableChartProps {
  chartType: DeliverableChartType
  rows: readonly DeliverableRow[]
  columns: DeliverableColumns
  chartConfig?: Record<string, JsonValue>
  ariaLabel: string
  minHeight?: number
  loading?: boolean
  linkageKeys?: readonly string[]
  onTriggerLinkage?: (filters: Record<string, Scalar>) => void
  className?: string
  'data-testid'?: string
}

export function DeliverableChart({
  chartType,
  rows,
  columns,
  chartConfig,
  ariaLabel,
  minHeight = 240,
  loading = false,
  linkageKeys = [],
  onTriggerLinkage,
  className = '',
  'data-testid': testId,
}: DeliverableChartProps) {
  const hostRef = useRef<HTMLDivElement>(null)
  const [height, setHeight] = useState(minHeight)
  const needsExtended = EXTENDED_CHART_TYPES.has(chartType)
  const [extendedLoaded, setExtendedLoaded] = useState(extendedRegistered)
  const [extendedError, setExtendedError] = useState<string | null>(null)
  const isExtendedReady = !needsExtended || extendedRegistered || extendedLoaded
  const [themeTokens, setThemeTokens] = useState<ChartThemeTokens | undefined>(() =>
    typeof document !== 'undefined' ? readChartThemeTokens() : undefined,
  )

  useEffect(() => {
    const el = hostRef.current
    if (!el || typeof ResizeObserver === 'undefined') {
      return
    }
    const observer = new ResizeObserver(([entry]) => {
      const next = Math.floor(entry?.contentRect.height ?? 0)
      if (next >= minHeight) {
        setHeight(next)
      }
    })
    observer.observe(el)
    return () => {
      observer.disconnect()
    }
  }, [minHeight])

  useEffect(() => {
    if (typeof document === 'undefined') {
      return
    }
    return observeDocumentThemeChange(() => {
      setThemeTokens(readChartThemeTokens())
    })
  }, [])

  useEffect(() => {
    if (!needsExtended || extendedRegistered) {
      return
    }
    let cancelled = false
    void ensureExtendedEChartsRegistered()
      .then(() => {
        if (!cancelled) {
          setExtendedLoaded(true)
          setExtendedError(null)
        }
      })
      .catch(() => {
        if (!cancelled) {
          setExtendedError('扩展图表引擎加载失败，请刷新页面后重试')
        }
      })
    return () => {
      cancelled = true
    }
  }, [needsExtended])

  const built = useMemo(
    () =>
      buildDeliverableChartOption({
        chartType,
        rows,
        columns,
        chartConfig,
        ariaLabel,
        themeTokens,
      }),
    [ariaLabel, chartConfig, chartType, columns, rows, themeTokens],
  )

  const handleChartItemClick = (params: ECElementEvent) => {
    if (!onTriggerLinkage || linkageKeys.length === 0) {
      return
    }
    const nextFilters = extractLinkageFromChartClick(params, {
      rows,
      linkageKeys,
      primaryDimensionField: built.primaryDimensionField,
    })
    if (nextFilters) {
      onTriggerLinkage(nextFilters)
    }
  }

  return (
    <div
      ref={hostRef}
      data-testid={testId}
      style={{ minHeight: `${String(minHeight)}px` }}
      className={`flex w-full min-w-0 flex-1 flex-col ${className}`.trim()}
    >
      {built.issue ? (
        <div
          role="status"
          className="flex flex-1 items-center justify-center rounded-md border border-dashed border-separator bg-surface-secondary px-4 py-6 text-center text-xs text-muted"
        >
          {built.issue}
        </div>
      ) : (
        <Chart
          height={height}
          ariaLabel={ariaLabel}
          loading={loading || !isExtendedReady}
          error={needsExtended ? extendedError : null}
          empty={rows.length === 0}
          emptyTitle="暂无可展示数据"
          emptyDescription="调整筛选条件或刷新画布后将在此显示图表"
          option={built.option}
          onItemClick={onTriggerLinkage && linkageKeys.length > 0 ? handleChartItemClick : undefined}
        />
      )}
    </div>
  )
}
