import { Button } from '@heroui/react'
import { AlertTriangle, ChevronRight, GitBranch, Layers, X } from 'lucide-react'
import { useEffect, useMemo, useRef, useState } from 'react'

import type { JsonValue, Scalar } from '@/api/generated/model'
import { Chart } from '@/components/charts/Chart'
import {
  buildChartBrushConfig,
  buildDrillLinkageFilters,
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
  onTriggerLinkage?: (filters: Record<string, Scalar | Scalar[]>) => void
  enableBrush?: boolean
  isProtected?: boolean
  truncated?: boolean
  totalRowCount?: number
  additiveColumns?: ReadonlySet<string>
  onCreateBranchFromSelection?: (selection: ChartBranchSelection) => void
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
  enableBrush = false,
  isProtected = false,
  truncated = false,
  totalRowCount,
  additiveColumns,
  onCreateBranchFromSelection,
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
  const [drillPath, setDrillPath] = useState<ChartDrillCrumb[]>([])
  const [brushSelection, setBrushSelection] = useState<ChartBrushSelection | null>(null)

  const selectionAllowed = canEnableChartSelection({ suppressed: isProtected })
  const drillHierarchy = useMemo(
    () => (selectionAllowed ? readDrillHierarchy(chartConfig, columns) : []),
    [chartConfig, columns, selectionAllowed],
  )
  const drillView = useMemo(
    () =>
      computeDrillView({
        rows,
        columns,
        drillHierarchy,
        drillPath,
        isProtected: !selectionAllowed,
        truncated,
        totalRowCount,
        additiveColumns,
      }),
    [additiveColumns, columns, drillHierarchy, drillPath, rows, selectionAllowed, totalRowCount, truncated],
  )

  const effectiveRows = drillView.enabled ? drillView.filteredRows : rows
  const effectiveChartConfig = useMemo<Record<string, JsonValue> | undefined>(() => {
    if (!drillView.enabled || !drillView.activeField) {
      return chartConfig
    }
    return {
      ...(chartConfig ?? {}),
      x_field: drillView.activeField,
      category_field: drillView.activeField,
    }
  }, [chartConfig, drillView.activeField, drillView.enabled])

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
        rows: effectiveRows,
        columns,
        chartConfig: effectiveChartConfig,
        ariaLabel,
        themeTokens,
      }),
    [ariaLabel, chartType, columns, effectiveChartConfig, effectiveRows, themeTokens],
  )

  const canBrushChart =
    selectionAllowed &&
    enableBrush &&
    (chartType === 'bar' || chartType === 'line') &&
    Boolean(built.primaryDimensionField) &&
    effectiveRows.length > 0

  const optionWithBrush = useMemo(() => {
    if (!built.option) return null
    const baseOption: Record<string, unknown> = { ...built.option }
    if (
      drillView.enabled &&
      drillView.rowDisplayLabels &&
      (chartType === 'bar' || chartType === 'line') &&
      baseOption.xAxis &&
      typeof baseOption.xAxis === 'object'
    ) {
      baseOption.xAxis = {
        ...(baseOption.xAxis as Record<string, unknown>),
        data: drillView.rowDisplayLabels,
      }
    }
    if (!canBrushChart) return baseOption
    return {
      ...baseOption,
      ...buildChartBrushConfig(true),
    }
  }, [built.option, canBrushChart, chartType, drillView.enabled, drillView.rowDisplayLabels])

  const orderedPrimaryValues = useMemo<Array<Scalar | null | undefined>>(() => {
    if (drillView.enabled && drillView.rowDrillKeys.length === effectiveRows.length) {
      return drillView.rowDrillKeys
    }
    const dimField = built.primaryDimensionField
    if (!dimField) return []
    return effectiveRows.map((row) => row[dimField])
  }, [built.primaryDimensionField, drillView.enabled, drillView.rowDrillKeys, effectiveRows])

  const effectiveSelection = useMemo(
    () => (selectionAllowed ? buildEffectiveChartSelection(drillPath, brushSelection) : { predicates: [] }),
    [brushSelection, drillPath, selectionAllowed],
  )

  const handleChartItemClick = (params: ECElementEvent) => {
    if (!selectionAllowed) return

    if (drillView.enabled && drillView.canDrillDown && drillView.activeField) {
      const idx = typeof params.dataIndex === 'number' ? params.dataIndex : -1
      const clickedVal =
        (idx >= 0 ? drillView.rowDrillKeys[idx] : undefined) ??
        (idx >= 0 ? effectiveRows[idx]?.[drillView.activeField] : undefined) ??
        (params.name ? params.name : null)
      if (clickedVal !== null && clickedVal !== '') {
        const nextPath: ChartDrillCrumb[] = [...drillPath, { field: drillView.activeField, value: clickedVal }]
        setDrillPath(nextPath)
        setBrushSelection(null)
        if (onTriggerLinkage && linkageKeys.length > 0) {
          const nextLinkage = buildDrillLinkageFilters(nextPath, null, linkageKeys)
          if (Object.keys(nextLinkage).length > 0) {
            onTriggerLinkage(nextLinkage)
          }
        }
        return
      }
    }

    if (!onTriggerLinkage || linkageKeys.length === 0) {
      return
    }
    const singleClickFilters = extractLinkageFromChartClick(params, {
      rows: effectiveRows,
      linkageKeys,
      primaryDimensionField: built.primaryDimensionField,
    })
    if (singleClickFilters) {
      // 保留完整父层下钻路径，避免下钻后单点联动丢掉上级约束
      const merged: Record<string, Scalar | Scalar[]> = {
        ...buildDrillLinkageFilters(drillPath, null, linkageKeys),
        ...singleClickFilters,
      }
      onTriggerLinkage(merged)
    }
  }

  const handleBrushResult = (params: unknown) => {
    if (!canBrushChart || !built.primaryDimensionField) return
    const values = extractBrushedValuesFromEvent(params, orderedPrimaryValues)
    if (values.length === 0) {
      setBrushSelection(null)
      return
    }
    const selection: ChartBrushSelection = { field: built.primaryDimensionField, values }
    setBrushSelection(selection)
    if (onTriggerLinkage) {
      const nextLinkage = buildDrillLinkageFilters(drillPath, selection, linkageKeys)
      if (Object.keys(nextLinkage).length > 0) {
        onTriggerLinkage(nextLinkage)
      }
    }
  }

  return (
    <div
      ref={hostRef}
      data-testid={testId}
      style={{ minHeight: `${String(minHeight)}px` }}
      className={`flex w-full min-w-0 flex-1 flex-col gap-2 ${className}`.trim()}
    >
      {drillView.enabled ? (
        <div
          aria-label="多层级下钻导航"
          data-testid="chart-drill-breadcrumbs"
          className="flex flex-wrap items-center gap-1 rounded-md border border-separator bg-surface-secondary px-2 py-1 text-[11px]"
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
                    const nextPath = drillPath.slice(0, crumb.depth)
                    setDrillPath(nextPath)
                    setBrushSelection(null)
                    if (onTriggerLinkage && linkageKeys.length > 0 && nextPath.length > 0) {
                      const nextLinkage = buildDrillLinkageFilters(nextPath, null, linkageKeys)
                      if (Object.keys(nextLinkage).length > 0) {
                        onTriggerLinkage(nextLinkage)
                      }
                    }
                  }}
                >
                  {crumb.label}
                </Button>
              </span>
            )
          })}
          {drillView.canDrillDown ? (
            <span className="ms-auto text-[11px] text-muted">
              点击柱/点可下钻至「{drillHierarchy[drillView.depth + 1]}」
            </span>
          ) : (
            <span className="ms-auto text-[11px] text-muted">已达最细层级（点击面包屑上卷）</span>
          )}
        </div>
      ) : null}

      {drillView.enabled && drillView.drillNotice ? (
        <div
          role="note"
          data-testid="chart-drill-notice"
          className={`flex items-start gap-1.5 rounded-md border px-2.5 py-1.5 text-[11px] leading-snug ${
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
          data-testid="chart-brush-selection-bar"
          className="flex flex-wrap items-center justify-between gap-1.5 rounded-md border border-accent-border bg-accent-soft px-2.5 py-1.5 text-[11px] text-accent-soft-foreground"
        >
          <span>
            当前选区（保留完整路径）：<strong>{formatSelectionPredicatesSummary(effectiveSelection.predicates)}</strong>
          </span>
          <div className="flex items-center gap-1.5">
            {onCreateBranchFromSelection ? (
              <Button
                type="button"
                size="sm"
                variant="primary"
                data-testid="chart-brush-create-branch-btn"
                className="h-6 px-2 text-[11px]"
                onPress={() => {
                  onCreateBranchFromSelection(effectiveSelection)
                }}
              >
                <GitBranch className="size-3" aria-hidden="true" />
                <span>基于选区创建画布分支</span>
              </Button>
            ) : null}
            <Button
              type="button"
              size="sm"
              variant="outline"
              className="h-6 px-1.5 text-[11px]"
              onPress={() => {
                setBrushSelection(null)
                if (!brushSelection) {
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
          empty={effectiveRows.length === 0}
          emptyTitle="暂无可展示数据"
          emptyDescription="调整筛选条件或刷新画布后将在此显示图表"
          option={optionWithBrush}
          onItemClick={
            selectionAllowed && (drillView.canDrillDown || (onTriggerLinkage && linkageKeys.length > 0))
              ? handleChartItemClick
              : undefined
          }
          onBrushEnd={canBrushChart ? handleBrushResult : undefined}
          onBrushSelected={canBrushChart ? handleBrushResult : undefined}
        />
      )}
    </div>
  )
}
