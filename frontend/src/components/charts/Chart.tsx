import { Button, Card, Skeleton } from '@heroui/react'
import { AlertCircle, BarChart3 } from 'lucide-react'
import { useEffect, useRef, useState, type ReactNode } from 'react'

import { buildEChartsTheme, observeDocumentThemeChange, readChartThemeTokens } from '@/components/charts/chart-theme'
import type { AppChartOption, ChartRenderer, ECElementEvent, EChartsType } from '@/components/charts/echarts-runtime'

export interface ChartProps {
  /** ECharts 配置项；无数据时可传 null/undefined 或配合 empty 展示空态 */
  option?: AppChartOption | null
  /** 图表标题（可选，展示在顶部并作为默认无障碍名称） */
  title?: string
  /** 副标题或口径说明（可选） */
  description?: string
  /** 标题栏右侧扩展操作区（可选） */
  headerExtra?: ReactNode
  /** 加载态 */
  loading?: boolean
  /** 加载态无障碍与辅助文案，默认「正在加载图表数据」 */
  loadingText?: string
  /** 空数据态 */
  empty?: boolean
  /** 空态标题，默认「暂无图表数据」 */
  emptyTitle?: string
  /** 空态说明，默认「调整筛选条件或完成计算后将在此展示」 */
  emptyDescription?: string
  /** 空态操作区（可选） */
  emptyAction?: ReactNode
  /** 错误态（支持 boolean、错误文案或 Error） */
  error?: boolean | string | Error | null
  /** 错误重试回调（提供时渲染「重新加载」按钮） */
  onRetry?: () => void
  /** 图表绘制区高度（px 数值或 CSS 长度），默认 280 */
  height?: number | string
  /** 渲染器类型，默认 canvas */
  renderer?: ChartRenderer
  /** ECharts setOption 的 notMerge，默认 true */
  notMerge?: boolean
  /** 图表容器无障碍名称（缺省时取 title 或「数据图表」） */
  ariaLabel?: string
  /** 是否以 HeroUI Card 包裹；缺省时在传入 title / description / headerExtra 时自动启用 */
  framed?: boolean
  /** 实例就绪回调 */
  onChartReady?: (instance: EChartsType) => void
  /** 点击数据项回调 */
  onItemClick?: (params: ECElementEvent) => void
  /** 矩形框选完成回调（ECharts brushEnd） */
  onBrushEnd?: (params: unknown) => void
  /** 矩形框选变化回调（ECharts brushSelected） */
  onBrushSelected?: (params: unknown) => void
  /** 容器额外类名 */
  className?: string
  /** 测试标识 */
  'data-testid'?: string
}

type EChartsRuntimeModule = typeof import('@/components/charts/echarts-runtime')

let cachedRuntimePromise: Promise<EChartsRuntimeModule> | null = null

function loadEChartsRuntime(): Promise<EChartsRuntimeModule> {
  if (!cachedRuntimePromise) {
    cachedRuntimePromise = import('@/components/charts/echarts-runtime').catch((err: unknown) => {
      cachedRuntimePromise = null
      throw err
    })
  }
  return cachedRuntimePromise
}

function resolveHeight(height: number | string): string {
  return typeof height === 'number' ? `${String(height)}px` : height
}

function resolveErrorText(error: boolean | string | Error | null | undefined): string {
  if (typeof error === 'string' && error.trim()) {
    return error.trim()
  }
  if (error instanceof Error && error.message.trim()) {
    return error.message.trim()
  }
  return '无法加载图表数据，请稍后重试'
}

function prefersReducedMotion(): boolean {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') {
    return false
  }
  return window.matchMedia('(prefers-reduced-motion: reduce)').matches
}

function buildEffectiveOption(option: AppChartOption): AppChartOption {
  const reduced = prefersReducedMotion()
  return {
    ...option,
    aria: option.aria ?? { enabled: true },
    ...(reduced && option.animation === undefined ? { animation: false } : {}),
  }
}

function ChartLoadingView({ height, label }: { height: string; label: string }) {
  return (
    <div
      role="status"
      aria-live="polite"
      aria-label={label}
      style={{ minHeight: height }}
      className="flex w-full flex-col justify-between gap-4 rounded-md bg-surface-secondary p-4"
    >
      <span className="sr-only">{label}…</span>
      <div className="flex items-center justify-between gap-3">
        <Skeleton className="h-3.5 w-24 rounded-sm" />
        <div className="flex items-center gap-2">
          <Skeleton className="h-3 w-12 rounded-sm" />
          <Skeleton className="h-3 w-12 rounded-sm" />
        </div>
      </div>
      <div className="flex flex-1 items-end gap-3 px-2 pt-4">
        <Skeleton className="h-3/5 flex-1 rounded-sm" />
        <Skeleton className="h-4/5 flex-1 rounded-sm" />
        <Skeleton className="h-2/5 flex-1 rounded-sm" />
        <Skeleton className="h-5/6 flex-1 rounded-sm" />
        <Skeleton className="h-3/4 flex-1 rounded-sm" />
        <Skeleton className="h-1/2 flex-1 rounded-sm" />
      </div>
      <div className="flex items-center justify-between gap-2">
        <Skeleton className="h-3 w-10 rounded-sm" />
        <Skeleton className="h-3 w-10 rounded-sm" />
        <Skeleton className="h-3 w-10 rounded-sm" />
        <Skeleton className="h-3 w-10 rounded-sm" />
      </div>
    </div>
  )
}

function ChartEmptyView({
  height,
  title,
  description,
  action,
}: {
  height: string
  title: string
  description: string
  action?: ReactNode
}) {
  return (
    <div
      role="status"
      style={{ minHeight: height }}
      className="flex w-full flex-col items-center justify-center gap-2 rounded-md border border-dashed border-separator bg-surface-secondary px-4 py-6 text-center"
    >
      <div className="flex size-9 items-center justify-center rounded-md bg-surface-tertiary text-muted">
        <BarChart3 className="size-4" aria-hidden="true" />
      </div>
      <p className="text-sm font-medium text-foreground">{title}</p>
      <p className="max-w-sm text-xs leading-relaxed text-muted">{description}</p>
      {action ? <div className="mt-1">{action}</div> : null}
    </div>
  )
}

function ChartErrorView({ height, message, onRetry }: { height: string; message: string; onRetry?: () => void }) {
  return (
    <div
      role="alert"
      style={{ minHeight: height }}
      className="flex w-full flex-col items-center justify-center gap-2 rounded-md border border-danger-border bg-danger-soft px-4 py-6 text-center"
    >
      <div className="flex size-9 items-center justify-center rounded-md border border-danger-border bg-surface text-danger-soft-foreground">
        <AlertCircle className="size-4" aria-hidden="true" />
      </div>
      <p className="text-sm font-medium text-foreground">图表加载失败</p>
      <p className="max-w-sm text-xs leading-relaxed text-danger-soft-foreground">{message}</p>
      {onRetry ? (
        <Button type="button" size="sm" variant="outline" className="mt-1" onPress={onRetry}>
          重新加载
        </Button>
      ) : null}
    </div>
  )
}

export function Chart({
  option,
  title,
  description,
  headerExtra,
  loading = false,
  loadingText = '正在加载图表数据',
  empty = false,
  emptyTitle = '暂无图表数据',
  emptyDescription = '调整筛选条件或完成计算后将在此展示',
  emptyAction,
  error = null,
  onRetry,
  height = 280,
  renderer = 'canvas',
  notMerge = true,
  ariaLabel,
  framed,
  onChartReady,
  onItemClick,
  onBrushEnd,
  onBrushSelected,
  className = '',
  'data-testid': testId,
}: ChartProps) {
  const containerRef = useRef<HTMLDivElement | null>(null)
  const instanceRef = useRef<EChartsType | null>(null)
  const optionRef = useRef<AppChartOption | null | undefined>(option)
  const notMergeRef = useRef<boolean>(notMerge)
  const onChartReadyRef = useRef(onChartReady)
  const onItemClickRef = useRef(onItemClick)
  const onBrushEndRef = useRef(onBrushEnd)
  const onBrushSelectedRef = useRef(onBrushSelected)

  const [runtimeError, setRuntimeError] = useState<string | null>(null)
  const [runtimeAttempt, setRuntimeAttempt] = useState(0)

  const hasExplicitError = Boolean(error)
  const isEmpty = empty || !option
  const shouldRenderChart = !loading && !hasExplicitError && !isEmpty && !runtimeError

  useEffect(() => {
    optionRef.current = option
    notMergeRef.current = notMerge
    onChartReadyRef.current = onChartReady
    onItemClickRef.current = onItemClick
    onBrushEndRef.current = onBrushEnd
    onBrushSelectedRef.current = onBrushSelected
  }, [option, notMerge, onChartReady, onItemClick, onBrushEnd, onBrushSelected])

  useEffect(() => {
    if (!shouldRenderChart) {
      return
    }
    const container = containerRef.current
    if (!container) {
      return
    }

    let cancelled = false
    let resizeObserver: ResizeObserver | null = null
    let unsubscribeTheme: (() => void) | null = null

    const handleClick = (params: ECElementEvent) => {
      onItemClickRef.current?.(params)
    }
    const handleBrushEnd = (params: unknown) => {
      onBrushEndRef.current?.(params)
    }
    const handleBrushSelected = (params: unknown) => {
      onBrushSelectedRef.current?.(params)
    }

    void loadEChartsRuntime()
      .then((runtime) => {
        if (cancelled || !containerRef.current) {
          return
        }

        const initialTheme = buildEChartsTheme(readChartThemeTokens())
        const chart = runtime.initChart(containerRef.current, initialTheme, { renderer })
        instanceRef.current = chart

        if (optionRef.current) {
          chart.setOption(buildEffectiveOption(optionRef.current), { notMerge: notMergeRef.current })
        }

        chart.on('click', handleClick)
        chart.on('brushEnd', handleBrushEnd)
        chart.on('brushSelected', handleBrushSelected)
        onChartReadyRef.current?.(chart)

        if (typeof ResizeObserver !== 'undefined') {
          resizeObserver = new ResizeObserver(() => {
            if (!chart.isDisposed()) {
              chart.resize()
            }
          })
          resizeObserver.observe(containerRef.current)
        }

        unsubscribeTheme = observeDocumentThemeChange(() => {
          if (!chart.isDisposed()) {
            const nextTheme = buildEChartsTheme(readChartThemeTokens())
            chart.setTheme(nextTheme)
          }
        })
      })
      .catch((err: unknown) => {
        if (!cancelled) {
          setRuntimeError(err instanceof Error && err.message ? err.message : '图表引擎加载失败，请重试')
        }
      })

    return () => {
      cancelled = true
      resizeObserver?.disconnect()
      unsubscribeTheme?.()
      const chart = instanceRef.current
      if (chart) {
        chart.off('click', handleClick)
        chart.off('brushEnd', handleBrushEnd)
        chart.off('brushSelected', handleBrushSelected)
        chart.dispose()
        instanceRef.current = null
      }
    }
  }, [shouldRenderChart, renderer, runtimeAttempt])

  useEffect(() => {
    const chart = instanceRef.current
    if (!shouldRenderChart || !chart || chart.isDisposed()) {
      return
    }
    chart.setOption(buildEffectiveOption(option), { notMerge })
  }, [shouldRenderChart, option, notMerge])

  const resolvedHeight = resolveHeight(height)
  const computedAriaLabel = ariaLabel ?? title ?? '数据图表'
  const hasHeader = Boolean(title || description || headerExtra)
  const useCardFrame = framed ?? hasHeader

  const handleRetry = () => {
    if (runtimeError) {
      setRuntimeError(null)
      setRuntimeAttempt((prev) => prev + 1)
    }
    onRetry?.()
  }

  let body: ReactNode
  if (loading) {
    body = <ChartLoadingView height={resolvedHeight} label={loadingText} />
  } else if (hasExplicitError || runtimeError) {
    body = (
      <ChartErrorView
        height={resolvedHeight}
        message={hasExplicitError ? resolveErrorText(error) : (runtimeError ?? '图表引擎加载失败，请重试')}
        onRetry={onRetry || runtimeError ? handleRetry : undefined}
      />
    )
  } else if (isEmpty) {
    body = (
      <ChartEmptyView height={resolvedHeight} title={emptyTitle} description={emptyDescription} action={emptyAction} />
    )
  } else {
    body = (
      <div
        ref={containerRef}
        role="img"
        aria-label={computedAriaLabel}
        style={{ height: resolvedHeight }}
        className="w-full min-w-0"
      />
    )
  }

  const headerNode = hasHeader ? (
    <div className="flex min-w-0 flex-wrap items-start justify-between gap-2">
      <div className="flex min-w-0 flex-col gap-0.5">
        {title ? (
          <h3 className="truncate text-sm font-semibold text-foreground" title={title}>
            {title}
          </h3>
        ) : null}
        {description ? <p className="text-xs leading-relaxed text-muted">{description}</p> : null}
      </div>
      {headerExtra ? <div className="flex shrink-0 items-center gap-2">{headerExtra}</div> : null}
    </div>
  ) : null

  if (useCardFrame) {
    return (
      <Card
        data-testid={testId}
        className={`flex min-w-0 flex-col gap-3 rounded-lg border border-separator bg-surface p-4 ${className}`.trim()}
      >
        {headerNode}
        {body}
      </Card>
    )
  }

  return (
    <div data-testid={testId} className={`flex min-w-0 flex-col gap-3 ${className}`.trim()}>
      {headerNode}
      {body}
    </div>
  )
}
