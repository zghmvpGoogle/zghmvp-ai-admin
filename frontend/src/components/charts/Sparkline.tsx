import { EMPTY_DISPLAY, formatNumber } from '@/lib/format'

export type SparklineVariant = 'line' | 'bar' | 'progress' | 'bullet'
export type SparklineTone = 'chart' | 'accent' | 'success' | 'warning' | 'danger' | 'muted'

export interface SparklineProps {
  /** 数值序列（line / bar 使用；progress / bullet 未传 value 时取最后一个有效值） */
  data?: readonly (number | null | undefined)[]
  /** 单值模式（progress / bullet 使用） */
  value?: number | null
  /** 目标值（bullet 模式绘制目标刻度线） */
  target?: number | null
  /** 数值范围下限（不传时 line/bar 按数据自动计算，progress/bullet 默认 0） */
  min?: number
  /** 数值范围上限（不传时 line/bar 按数据自动计算，progress/bullet 默认 100） */
  max?: number
  /** 迷你图类型，默认 line */
  variant?: SparklineVariant
  /** 语义颜色角色，默认 chart（跟随 --chart-1 极客蓝） */
  tone?: SparklineTone
  /** SVG 宽度（px），默认 80 */
  width?: number
  /** SVG 高度（px），默认 24 */
  height?: number
  /** 折线描边宽度（px），默认 1.5 */
  strokeWidth?: number
  /** line 模式是否绘制浅色面积填充，默认 false */
  showArea?: boolean
  /** line 模式是否绘制末尾数据圆点，默认 true */
  showEndDot?: boolean
  /** 数值单位（如「分」「%」），用于生成无障碍摘要 */
  unit?: string
  /** 自定义无障碍名称；缺省时自动生成简体中文摘要 */
  ariaLabel?: string
  /** 无有效数据时的占位文案，默认「—」 */
  emptyText?: string
  /** 额外类名 */
  className?: string
  /** 测试标识 */
  'data-testid'?: string
}

const TONE_CLASS_MAP: Record<SparklineTone, string> = {
  chart: 'text-chart-1',
  accent: 'text-accent',
  success: 'text-success',
  warning: 'text-warning',
  danger: 'text-danger',
  muted: 'text-muted',
}

function isFiniteNumber(val: number | null | undefined): val is number {
  return typeof val === 'number' && Number.isFinite(val)
}

function formatWithUnit(val: number, unit?: string): string {
  const formatted = formatNumber(val, { maximumFractionDigits: 2 })
  return unit ? `${formatted} ${unit}` : formatted
}

function roundCoord(val: number): string {
  return Number(val.toFixed(2)).toString()
}

function clampRatio(val: number, min: number, max: number): number {
  const span = max - min
  if (span <= 0) {
    return 0
  }
  return Math.min(1, Math.max(0, (val - min) / span))
}

function buildSeriesAriaLabel(points: readonly number[], unit?: string): string {
  const first = points[0]
  const last = points[points.length - 1]
  if (first === undefined || last === undefined) {
    return '暂无趋势数据'
  }
  if (points.length === 1) {
    return `仅 1 期数据：${formatWithUnit(first, unit)}`
  }
  const trendText = last > first ? '整体上升' : last < first ? '整体下降' : '整体持平'
  return `近 ${String(points.length)} 期趋势：从 ${formatWithUnit(first, unit)}到 ${formatWithUnit(last, unit)}，${trendText}`
}

export function Sparkline({
  data,
  value,
  target,
  min,
  max,
  variant = 'line',
  tone = 'chart',
  width = 80,
  height = 24,
  strokeWidth = 1.5,
  showArea = false,
  showEndDot = true,
  unit,
  ariaLabel,
  emptyText = EMPTY_DISPLAY,
  className = '',
  'data-testid': testId,
}: SparklineProps) {
  const safeWidth = Math.max(16, width)
  const safeHeight = Math.max(12, height)
  const validPoints = (data ?? []).filter(isFiniteNumber)
  const toneClass = TONE_CLASS_MAP[tone]

  if (variant === 'progress' || variant === 'bullet') {
    const resolvedValue = isFiniteNumber(value) ? value : validPoints[validPoints.length - 1]
    if (!isFiniteNumber(resolvedValue)) {
      return (
        <span
          data-testid={testId}
          aria-label={ariaLabel ?? '暂无趋势数据'}
          className={`inline-flex items-center text-xs text-muted tabular-nums ${className}`.trim()}
        >
          {emptyText}
        </span>
      )
    }

    const domainMin = isFiniteNumber(min) ? min : 0
    const domainMax = isFiniteNumber(max) ? max : Math.max(100, resolvedValue, isFiniteNumber(target) ? target : 0)
    const valueRatio = clampRatio(resolvedValue, domainMin, domainMax)
    const trackHeight =
      variant === 'bullet' ? Math.max(6, Math.round(safeHeight * 0.42)) : Math.max(4, Math.round(safeHeight * 0.34))
    const trackY = (safeHeight - trackHeight) / 2
    const barWidth = valueRatio * safeWidth
    const trackRadius = Math.min(2, trackHeight / 2)

    const hasTarget = variant === 'bullet' && isFiniteNumber(target)
    const targetX = hasTarget
      ? Math.min(safeWidth - 1, Math.max(1, clampRatio(target, domainMin, domainMax) * safeWidth))
      : null

    const computedLabel =
      ariaLabel ??
      (variant === 'bullet' && hasTarget
        ? `实际值 ${formatWithUnit(resolvedValue, unit)}，目标值 ${formatWithUnit(target, unit)}`
        : `进度：${formatNumber(resolvedValue, { maximumFractionDigits: 2 })} / ${formatNumber(domainMax, { maximumFractionDigits: 2 })}`)

    return (
      <svg
        data-testid={testId}
        role="img"
        aria-label={computedLabel}
        width={safeWidth}
        height={safeHeight}
        viewBox={`0 0 ${String(safeWidth)} ${String(safeHeight)}`}
        className={`inline-block shrink-0 overflow-visible align-middle ${toneClass} ${className}`.trim()}
      >
        <title>{computedLabel}</title>
        <rect x={0} y={trackY} width={safeWidth} height={trackHeight} rx={trackRadius} className="fill-default" />
        <rect
          x={0}
          y={trackY}
          width={Number(barWidth.toFixed(2))}
          height={trackHeight}
          rx={trackRadius}
          fill="currentColor"
        />
        {targetX !== null ? (
          <line
            x1={Number(targetX.toFixed(2))}
            y1={Math.max(1, trackY - 3)}
            x2={Number(targetX.toFixed(2))}
            y2={Math.min(safeHeight - 1, trackY + trackHeight + 3)}
            strokeWidth={2}
            strokeLinecap="round"
            className="stroke-foreground"
          />
        ) : null}
      </svg>
    )
  }

  if (validPoints.length === 0) {
    return (
      <span
        data-testid={testId}
        aria-label={ariaLabel ?? '暂无趋势数据'}
        className={`inline-flex items-center text-xs text-muted tabular-nums ${className}`.trim()}
      >
        {emptyText}
      </span>
    )
  }

  const computedLabel = ariaLabel ?? buildSeriesAriaLabel(validPoints, unit)
  const padX = Math.max(2, strokeWidth + 1)
  const padY = Math.max(3, strokeWidth + 1.5)
  const innerWidth = Math.max(1, safeWidth - padX * 2)
  const innerHeight = Math.max(1, safeHeight - padY * 2)

  const minVal = isFiniteNumber(min) ? min : Math.min(...validPoints)
  const maxVal = isFiniteNumber(max) ? max : Math.max(...validPoints)
  const span = maxVal - minVal

  if (variant === 'bar') {
    const count = validPoints.length
    const gap = count > 1 ? Math.min(3, Math.max(1, Math.floor(innerWidth / (count * 4)))) : 0
    const barW = Math.max(2, (innerWidth - gap * (count - 1)) / count)
    const barBaseMin = isFiniteNumber(min) ? min : Math.min(0, minVal)
    const barSpan = maxVal - barBaseMin

    return (
      <svg
        data-testid={testId}
        role="img"
        aria-label={computedLabel}
        width={safeWidth}
        height={safeHeight}
        viewBox={`0 0 ${String(safeWidth)} ${String(safeHeight)}`}
        className={`inline-block shrink-0 overflow-visible align-middle ${toneClass} ${className}`.trim()}
      >
        <title>{computedLabel}</title>
        {validPoints.map((pt, idx) => {
          const ratio = barSpan === 0 ? 0.5 : Math.min(1, Math.max(0.08, (pt - barBaseMin) / barSpan))
          const barH = Math.max(2, ratio * innerHeight)
          const x = padX + idx * (barW + gap)
          const y = padY + (innerHeight - barH)
          return (
            <rect
              key={idx}
              x={Number(x.toFixed(2))}
              y={Number(y.toFixed(2))}
              width={Number(barW.toFixed(2))}
              height={Number(barH.toFixed(2))}
              rx={1}
              fill="currentColor"
              fillOpacity={idx === count - 1 ? 1 : 0.72}
            />
          )
        })}
      </svg>
    )
  }

  // line 变体
  if (validPoints.length === 1) {
    const cx = safeWidth / 2
    const cy = safeHeight / 2
    return (
      <svg
        data-testid={testId}
        role="img"
        aria-label={computedLabel}
        width={safeWidth}
        height={safeHeight}
        viewBox={`0 0 ${String(safeWidth)} ${String(safeHeight)}`}
        className={`inline-block shrink-0 overflow-visible align-middle ${toneClass} ${className}`.trim()}
      >
        <title>{computedLabel}</title>
        <circle
          cx={Number(cx.toFixed(2))}
          cy={Number(cy.toFixed(2))}
          r={Math.max(2, strokeWidth + 0.75)}
          fill="currentColor"
        />
      </svg>
    )
  }

  const coords = validPoints.map((pt, idx) => {
    const x = padX + (idx / (validPoints.length - 1)) * innerWidth
    const normalized = span === 0 ? 0.5 : (pt - minVal) / span
    const y = padY + (1 - normalized) * innerHeight
    return { x, y }
  })

  const linePath = coords
    .map((coord, idx) => `${idx === 0 ? 'M' : 'L'} ${roundCoord(coord.x)} ${roundCoord(coord.y)}`)
    .join(' ')

  const firstCoord = coords[0]
  const lastCoord = coords[coords.length - 1]
  const baselineY = safeHeight - padY
  const areaPath =
    showArea && firstCoord && lastCoord
      ? `${linePath} L ${roundCoord(lastCoord.x)} ${roundCoord(baselineY)} L ${roundCoord(firstCoord.x)} ${roundCoord(baselineY)} Z`
      : null

  return (
    <svg
      data-testid={testId}
      role="img"
      aria-label={computedLabel}
      width={safeWidth}
      height={safeHeight}
      viewBox={`0 0 ${String(safeWidth)} ${String(safeHeight)}`}
      className={`inline-block shrink-0 overflow-visible align-middle ${toneClass} ${className}`.trim()}
    >
      <title>{computedLabel}</title>
      {areaPath ? <path d={areaPath} fill="currentColor" fillOpacity={0.14} /> : null}
      <path
        d={linePath}
        fill="none"
        stroke="currentColor"
        strokeWidth={strokeWidth}
        strokeLinecap="round"
        strokeLinejoin="round"
      />
      {showEndDot && lastCoord ? (
        <circle
          cx={Number(lastCoord.x.toFixed(2))}
          cy={Number(lastCoord.y.toFixed(2))}
          r={Math.max(2, strokeWidth + 0.5)}
          fill="currentColor"
        />
      ) : null}
    </svg>
  )
}
