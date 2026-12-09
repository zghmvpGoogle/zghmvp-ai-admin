import { Button, Card, Skeleton } from '@heroui/react'
import { AlertCircle, Minus, TrendingDown, TrendingUp } from 'lucide-react'
import type { ReactNode } from 'react'

import { EMPTY_DISPLAY, formatBytes, formatNumber, formatPercent, type FormatNumberOptions } from '@/lib/format'

export type KpiTrendDirection = 'up' | 'down' | 'flat'
export type KpiTrendTone = 'positive' | 'negative' | 'neutral'

export interface KpiDelta {
  /** 环比变化值（percent 模式如 0.052 -> +5.2%，number 模式如 -2.4 -> -2.4） */
  value: number | null | undefined
  /** 变化值格式化方式，默认 percent */
  format?: 'percent' | 'number'
  /** 最小小数位 */
  minimumFractionDigits?: number
  /** 最大小数位 */
  maximumFractionDigits?: number
  /** number 模式下的单位（如「分」「人」） */
  unit?: string
  /** 对比说明，默认「较上月」 */
  label?: string
  /** 显式指定语义色；缺省时自动按涨跌与 invertPolarity 推导 */
  tone?: KpiTrendTone
  /** 是否反转涨跌语义（如异常数下降为正向），默认 false */
  invertPolarity?: boolean
}

export interface KpiCardProps {
  /** 指标名称 */
  label: string
  /** 指标数值；为 null / undefined / NaN 时显示空值占位符 */
  value: number | string | null | undefined
  /** 数值为 number 时的格式化方式，默认 number */
  valueFormat?: 'number' | 'percent' | 'bytes'
  /** 传给 formatNumber / formatPercent 的格式化参数 */
  formatOptions?: FormatNumberOptions
  /** 数值单位（如「人」「分」「%」），仅在存在有效值时显示 */
  unit?: string
  /** 环比变化配置 */
  delta?: KpiDelta | null
  /** 底部辅助说明 */
  description?: string
  /** 标题行右侧扩展位（如状态标签） */
  extra?: ReactNode
  /** 指标卡内嵌迷你趋势图（如 <Sparkline />） */
  sparkline?: ReactNode
  /** 加载态 */
  loading?: boolean
  /** 错误态（支持 boolean、错误文案或 Error） */
  error?: boolean | string | Error | null
  /** 错误重试回调 */
  onRetry?: () => void
  /** 空值占位文本，默认「—」 */
  emptyText?: string
  /** 额外类名 */
  className?: string
  /** 测试标识 */
  'data-testid'?: string
}

const TREND_TONE_CLASS: Record<KpiTrendTone, string> = {
  positive: 'text-success-soft-foreground',
  negative: 'text-danger-soft-foreground',
  neutral: 'text-muted',
}

function resolveFormattedValue(
  value: number | string | null | undefined,
  valueFormat: 'number' | 'percent' | 'bytes',
  formatOptions: FormatNumberOptions | undefined,
  emptyText: string,
): { display: string; isEmpty: boolean } {
  if (value === null || value === undefined) {
    return { display: emptyText, isEmpty: true }
  }
  if (typeof value === 'string') {
    const trimmed = value.trim()
    return trimmed ? { display: trimmed, isEmpty: false } : { display: emptyText, isEmpty: true }
  }
  if (!Number.isFinite(value)) {
    return { display: emptyText, isEmpty: true }
  }
  if (valueFormat === 'percent') {
    return {
      display: formatPercent(value, {
        minimumFractionDigits: formatOptions?.minimumFractionDigits,
        maximumFractionDigits: formatOptions?.maximumFractionDigits,
        emptyText,
      }),
      isEmpty: false,
    }
  }
  if (valueFormat === 'bytes') {
    return { display: formatBytes(value, { emptyText }), isEmpty: false }
  }
  return { display: formatNumber(value, { ...formatOptions, emptyText }), isEmpty: false }
}

function resolveDeltaMeta(delta: KpiDelta): {
  direction: KpiTrendDirection
  tone: KpiTrendTone
  directionLabel: string
  formatted: string
  label: string
} | null {
  const raw = delta.value
  if (raw === null || raw === undefined || !Number.isFinite(raw)) {
    return null
  }

  const direction: KpiTrendDirection = raw > 0 ? 'up' : raw < 0 ? 'down' : 'flat'
  const directionLabel = direction === 'up' ? '上升' : direction === 'down' ? '下降' : '持平'

  let tone: KpiTrendTone
  if (delta.tone) {
    tone = delta.tone
  } else if (direction === 'flat') {
    tone = 'neutral'
  } else if (delta.invertPolarity) {
    tone = direction === 'down' ? 'positive' : 'negative'
  } else {
    tone = direction === 'up' ? 'positive' : 'negative'
  }

  const absVal = Math.abs(raw)
  const sign = raw > 0 ? '+' : raw < 0 ? '-' : ''
  const format = delta.format ?? 'percent'
  const core =
    format === 'percent'
      ? formatPercent(absVal, {
          minimumFractionDigits: delta.minimumFractionDigits ?? 0,
          maximumFractionDigits: delta.maximumFractionDigits ?? 1,
        })
      : formatNumber(absVal, {
          minimumFractionDigits: delta.minimumFractionDigits ?? 0,
          maximumFractionDigits: delta.maximumFractionDigits ?? 2,
        })
  const formatted = format === 'number' && delta.unit ? `${sign}${core} ${delta.unit}` : `${sign}${core}`

  return {
    direction,
    tone,
    directionLabel,
    formatted,
    label: delta.label ?? '较上月',
  }
}

function resolveErrorMessage(error: boolean | string | Error): string {
  if (typeof error === 'string' && error.trim()) {
    return error.trim()
  }
  if (error instanceof Error && error.message.trim()) {
    return error.message.trim()
  }
  return '指标加载失败，请稍后重试'
}

export function KpiCard({
  label,
  value,
  valueFormat = 'number',
  formatOptions,
  unit,
  delta,
  description,
  extra,
  sparkline,
  loading = false,
  error = null,
  onRetry,
  emptyText = EMPTY_DISPLAY,
  className = '',
  'data-testid': testId,
}: KpiCardProps) {
  if (loading) {
    return (
      <Card
        data-testid={testId}
        role="status"
        aria-label={`正在加载${label}`}
        className={`flex min-w-0 flex-col justify-between gap-2 rounded-lg border border-separator bg-surface p-3.5 ${className}`.trim()}
      >
        <span className="sr-only">正在加载{label}…</span>
        <Skeleton className="h-3.5 w-20 rounded-sm" />
        <Skeleton className="h-7 w-28 rounded-sm" />
        <Skeleton className="h-3.5 w-24 rounded-sm" />
      </Card>
    )
  }

  const hasError = Boolean(error)
  if (hasError && error) {
    return (
      <Card
        data-testid={testId}
        className={`flex min-w-0 flex-col justify-between gap-2 rounded-lg border border-separator bg-surface p-3.5 ${className}`.trim()}
      >
        <div className="flex min-w-0 items-center justify-between gap-2">
          <span className="truncate text-xs text-muted" title={label}>
            {label}
          </span>
          {extra ? <div className="shrink-0">{extra}</div> : null}
        </div>
        <div role="alert" className="flex items-start gap-1.5 text-xs text-danger-soft-foreground">
          <AlertCircle className="mt-0.5 size-3.5 shrink-0" aria-hidden="true" />
          <span className="min-w-0 leading-relaxed">{resolveErrorMessage(error)}</span>
        </div>
        {onRetry ? (
          <div className="flex items-center">
            <Button type="button" size="sm" variant="outline" onPress={onRetry}>
              重新加载
            </Button>
          </div>
        ) : null}
      </Card>
    )
  }

  const { display, isEmpty } = resolveFormattedValue(value, valueFormat, formatOptions, emptyText)
  const deltaMeta = delta ? resolveDeltaMeta(delta) : null

  return (
    <Card
      data-testid={testId}
      className={`flex min-w-0 flex-col justify-between gap-1.5 rounded-lg border border-separator bg-surface p-3.5 ${className}`.trim()}
    >
      <div className="flex min-w-0 items-center justify-between gap-2">
        <span className="truncate text-xs text-muted" title={label}>
          {label}
        </span>
        {extra ? <div className="shrink-0">{extra}</div> : null}
      </div>

      <div className="flex min-w-0 items-end justify-between gap-2">
        <div className="flex min-w-0 items-baseline gap-1">
          <span
            title={!isEmpty ? (unit ? `${display} ${unit}` : display) : undefined}
            className={`truncate text-2xl leading-tight font-semibold tracking-tight tabular-nums ${
              isEmpty ? 'text-muted' : 'text-foreground'
            }`}
          >
            {isEmpty ? (
              <>
                <span aria-hidden="true">{display}</span>
                <span className="sr-only">暂无数据</span>
              </>
            ) : (
              display
            )}
          </span>
          {!isEmpty && unit ? <span className="shrink-0 text-xs font-normal text-muted">{unit}</span> : null}
        </div>
        {sparkline ? <div className="shrink-0">{sparkline}</div> : null}
      </div>

      {deltaMeta || description ? (
        <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-0.5 text-xs">
          {deltaMeta ? (
            <span
              data-trend-tone={deltaMeta.tone}
              className={`inline-flex items-center gap-1 font-medium tabular-nums ${TREND_TONE_CLASS[deltaMeta.tone]}`}
            >
              {deltaMeta.direction === 'up' ? (
                <TrendingUp className="size-3.5 shrink-0" aria-hidden="true" />
              ) : deltaMeta.direction === 'down' ? (
                <TrendingDown className="size-3.5 shrink-0" aria-hidden="true" />
              ) : (
                <Minus className="size-3.5 shrink-0" aria-hidden="true" />
              )}
              <span className="sr-only">{deltaMeta.directionLabel}</span>
              <span>{deltaMeta.formatted}</span>
              <span className="font-normal text-muted">{deltaMeta.label}</span>
            </span>
          ) : null}
          {description ? (
            <span className="truncate text-muted tabular-nums" title={description}>
              {description}
            </span>
          ) : null}
        </div>
      ) : null}
    </Card>
  )
}
