import { Alert, Button, Card, Skeleton } from '@heroui/react'
import { Activity, AlertTriangle, Gauge, History, RefreshCw } from 'lucide-react'
import { useStore } from 'zustand'

import { ErrorCode, type AnalysisQuotaUsageItem } from '@/api/generated/model'
import { getGetAnalysisQuotasQueryKey, useGetAnalysisQuotas } from '@/api/generated/react-query/analysis/analysis'
import { ProChip, ProStatusDot, type ProChipColor } from '@/components/common/ProChip'
import { ApiError, isGloballyHandledClientError } from '@/lib/api-client'
import { formatNumber } from '@/lib/format'
import { withTenantQueryKey } from '@/lib/query-client'
import { sessionManager } from '@/lib/session-manager'

export interface AnalysisQuotasCardProps {
  /** 紧凑模式（适用于分析工作台顶部概览条等空间受限场景） */
  compact?: boolean
  /** 可选附加容器样式类名 */
  className?: string
}

interface ExternalSharingBadgeMeta {
  label: string
  tone: ProChipColor
  description: string
}

function resolveExternalSharingBadge(sharingEnabled: boolean, embedEnabled: boolean): ExternalSharingBadgeMeta {
  if (sharingEnabled && embedEnabled) {
    return {
      label: '外链：链接 + 嵌入',
      tone: 'success',
      description: '已开启外部只读分享链接与受控 iframe 嵌入能力',
    }
  }
  if (sharingEnabled) {
    return {
      label: '外链：仅链接',
      tone: 'accent',
      description: '已开启外部只读分享链接，受控 iframe 嵌入保持关闭',
    }
  }
  return {
    label: '外链：默认关闭',
    tone: 'default',
    description: '外部只读分享链接与受控嵌入默认关闭',
  }
}

function isPermissionDeniedError(error: unknown): boolean {
  if (error instanceof ApiError) {
    return error.status === 403 || error.code === ErrorCode.PERMISSION_DENIED
  }
  if (typeof error === 'object' && error !== null && 'code' in error) {
    return (error as { code?: unknown }).code === ErrorCode.PERMISSION_DENIED
  }
  return false
}

function resolveQuotasErrorMessage(error: unknown): string {
  if (error instanceof ApiError) {
    switch (error.code) {
      case ErrorCode.RATE_LIMITED:
        return '请求过于频繁，请稍后点击重试'
      case ErrorCode.INTERNAL_ERROR:
        return '服务暂时异常，未能获取分析配额概览，请稍后重试'
      default:
        return '加载分析配额与用量概览失败，请点击重试'
    }
  }
  return '网络连接异常，未能加载分析配额与用量概览，请点击重试'
}

function QuotaUsageTile({ item, compact }: { item: AnalysisQuotaUsageItem; compact: boolean }) {
  const isZeroLimitDisabled = item.exceeded && item.limit === 0 && item.used === 0
  const percent =
    item.limit > 0 ? Math.min(100, Math.max(0, Math.round((item.used / item.limit) * 100))) : item.used > 0 ? 100 : 0
  const isApproaching = !item.exceeded && item.limit > 0 && percent >= 80

  const containerToneClass = item.exceeded
    ? isZeroLimitDisabled
      ? 'border-warning-border bg-warning-soft'
      : 'border-danger-border bg-danger-soft'
    : 'border-separator bg-surface-secondary'

  const barToneClass = item.exceeded
    ? isZeroLimitDisabled
      ? 'bg-warning'
      : 'bg-danger'
    : isApproaching
      ? 'bg-warning'
      : 'bg-accent'

  const valueToneClass = item.exceeded
    ? isZeroLimitDisabled
      ? 'text-warning-soft-foreground'
      : 'text-danger-soft-foreground'
    : 'text-foreground'

  const statusBadge = item.exceeded
    ? isZeroLimitDisabled
      ? { label: '未开放', tone: 'warning' as const }
      : item.used > item.limit
        ? { label: '已超限', tone: 'danger' as const }
        : { label: '已达上限', tone: 'danger' as const }
    : isApproaching
      ? { label: '接近上限', tone: 'warning' as const }
      : null

  const usageText = `${formatNumber(item.used)} / ${formatNumber(item.limit)} ${item.unit}`
  const valueAriaText = statusBadge ? `${usageText}（${statusBadge.label}）` : usageText

  return (
    <div
      data-quota-key={item.key}
      data-exceeded={item.exceeded ? 'true' : 'false'}
      className={`flex flex-col rounded-md border ${compact ? 'gap-1.5 p-2.5' : 'gap-2 p-3'} ${containerToneClass}`}
    >
      <div className="flex items-center justify-between gap-2">
        <div className="flex min-w-0 items-center gap-1.5">
          {item.exceeded ? (
            <AlertTriangle
              aria-hidden="true"
              className={`size-3.5 shrink-0 ${isZeroLimitDisabled ? 'text-warning-soft-foreground' : 'text-danger-soft-foreground'}`}
            />
          ) : null}
          <span className="truncate text-xs font-medium text-foreground">{item.label}</span>
          {statusBadge ? <ProChip tone={statusBadge.tone}>{statusBadge.label}</ProChip> : null}
        </div>
        <span className={`shrink-0 text-xs font-semibold whitespace-nowrap tabular-nums ${valueToneClass}`}>
          {usageText}
        </span>
      </div>

      <div
        role="progressbar"
        aria-label={`${item.label}配额用量`}
        aria-valuemin={0}
        aria-valuemax={item.limit}
        aria-valuenow={item.used}
        aria-valuetext={valueAriaText}
        className="h-1.5 w-full overflow-hidden rounded-xs bg-default"
      >
        <div
          className={`h-full rounded-xs transition-[width] duration-200 motion-reduce:transition-none ${barToneClass}`}
          style={{ width: `${String(percent)}%` }}
        />
      </div>

      <div className="flex items-center justify-between gap-2 text-xs text-muted tabular-nums">
        <span>
          剩余 {formatNumber(item.remaining)} {item.unit}
        </span>
        <span>{item.limit > 0 ? `${formatNumber(percent)}%` : '套餐上限为 0'}</span>
      </div>
    </div>
  )
}

function QuotasLoadingSkeleton({ compact, className }: { compact: boolean; className: string }) {
  return (
    <Card
      aria-busy="true"
      aria-label="正在加载分析配额概览"
      data-testid="analysis-quotas-loading"
      className={`rounded-lg border border-separator bg-surface ${compact ? 'gap-2.5 p-3' : 'gap-3 p-4'} ${className}`.trim()}
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <Skeleton className="h-4 w-28 rounded-sm" />
          <Skeleton className="h-5 w-20 rounded-sm" />
          <Skeleton className="h-4 w-24 rounded-sm" />
          <Skeleton className="h-5 w-28 rounded-sm" />
        </div>
        <Skeleton className="h-7 w-16 rounded-md" />
      </div>

      <div className={`grid grid-cols-1 sm:grid-cols-2 xl:grid-cols-4 ${compact ? 'gap-2' : 'gap-2.5'}`}>
        {Array.from({ length: 4 }, (_, index) => (
          <div
            key={index}
            className={`flex flex-col rounded-md border border-separator bg-surface-secondary ${compact ? 'gap-1.5 p-2.5' : 'gap-2 p-3'}`}
          >
            <div className="flex items-center justify-between gap-2">
              <Skeleton className="h-3.5 w-16 rounded-sm" />
              <Skeleton className="h-3.5 w-20 rounded-sm" />
            </div>
            <Skeleton className="h-1.5 w-full rounded-xs" />
            <div className="flex items-center justify-between gap-2">
              <Skeleton className="h-3 w-16 rounded-sm" />
              <Skeleton className="h-3 w-8 rounded-sm" />
            </div>
          </div>
        ))}
      </div>

      <Skeleton className="h-8 w-full rounded-md" />
    </Card>
  )
}

export function AnalysisQuotasCard({ compact = false, className = '' }: AnalysisQuotasCardProps) {
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)
  const quotasQuery = useGetAnalysisQuotas({
    query: {
      queryKey: withTenantQueryKey(getGetAnalysisQuotasQueryKey(), tenantId),
      refetchOnWindowFocus: false,
    },
  })

  if (quotasQuery.isPending) {
    return <QuotasLoadingSkeleton compact={compact} className={className} />
  }

  if (quotasQuery.isError) {
    const error: unknown = quotasQuery.error
    if (isPermissionDeniedError(error) || isGloballyHandledClientError(error)) {
      return null
    }

    return (
      <Card
        data-testid="analysis-quotas-error"
        className={`rounded-lg border border-separator bg-surface ${compact ? 'p-3' : 'p-4'} ${className}`.trim()}
      >
        <div role="alert">
          <Alert status="danger">
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Title>无法加载分析配额概览</Alert.Title>
              <Alert.Description>{resolveQuotasErrorMessage(error)}</Alert.Description>
            </Alert.Content>
            <Button
              size="sm"
              variant="outline"
              onPress={() => {
                void quotasQuery.refetch()
              }}
            >
              重试
            </Button>
          </Alert>
        </div>
      </Card>
    )
  }

  if (quotasQuery.data.status !== 200) {
    return (
      <Card
        data-testid="analysis-quotas-error"
        className={`rounded-lg border border-separator bg-surface ${compact ? 'p-3' : 'p-4'} ${className}`.trim()}
      >
        <div role="alert">
          <Alert status="danger">
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Title>无法加载分析配额概览</Alert.Title>
              <Alert.Description>加载分析配额与用量概览失败，请点击重试</Alert.Description>
            </Alert.Content>
            <Button
              size="sm"
              variant="outline"
              onPress={() => {
                void quotasQuery.refetch()
              }}
            >
              重试
            </Button>
          </Alert>
        </div>
      </Card>
    )
  }

  const summary = quotasQuery.data.data
  const sharingBadge = resolveExternalSharingBadge(summary.external_sharing_enabled, summary.external_embed_enabled)
  const isConcurrencyCappedBySystem = summary.effective_concurrent_runs_limit < summary.max_analysis_concurrent_runs

  return (
    <Card
      aria-label="租户分析商业配额与用量概览"
      data-testid="analysis-quotas-card"
      data-compact={compact ? 'true' : 'false'}
      className={`rounded-lg border border-separator bg-surface ${compact ? 'gap-2.5 p-3' : 'gap-3 p-4'} ${className}`.trim()}
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <span className="inline-flex items-center gap-1.5 text-sm font-semibold text-foreground">
            <Gauge className="size-4 shrink-0 text-accent" aria-hidden="true" />
            <span>分析商业配额</span>
          </span>
          <ProChip tone="accent">{summary.plan_name}</ProChip>
          <span className="inline-flex items-center gap-1 text-xs whitespace-nowrap text-muted tabular-nums">
            <History className="size-3.5 shrink-0" aria-hidden="true" />
            <span>历史留存 {formatNumber(summary.analysis_history_retention_days)} 天</span>
          </span>
          <span title={sharingBadge.description}>
            <ProChip tone={sharingBadge.tone}>{sharingBadge.label}</ProChip>
          </span>
        </div>

        <Button
          size="sm"
          variant="ghost"
          aria-label="刷新分析配额"
          isDisabled={quotasQuery.isFetching}
          onPress={() => {
            void quotasQuery.refetch()
          }}
        >
          <RefreshCw
            aria-hidden="true"
            className={`size-3.5 ${quotasQuery.isFetching ? 'animate-spin motion-reduce:animate-none' : ''}`}
          />
          刷新
        </Button>
      </div>

      <div className={`grid grid-cols-1 sm:grid-cols-2 xl:grid-cols-4 ${compact ? 'gap-2' : 'gap-2.5'}`}>
        {summary.items.map((item) => (
          <QuotaUsageTile key={item.key} item={item} compact={compact} />
        ))}
      </div>

      <div
        data-testid="analysis-fairness-snapshot"
        className={`flex flex-wrap items-center justify-between gap-x-4 gap-y-1.5 rounded-md border border-separator bg-surface-secondary text-xs ${compact ? 'px-2.5 py-1.5' : 'px-3 py-2'}`}
      >
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
          <span className="inline-flex items-center gap-1.5 font-medium whitespace-nowrap text-foreground">
            <Activity className="size-3.5 shrink-0 text-muted" aria-hidden="true" />
            <span>公平并发调度</span>
          </span>
          <span className="whitespace-nowrap text-foreground tabular-nums">
            生效并发上限 {formatNumber(summary.effective_concurrent_runs_limit)} 个
          </span>
          <span className="whitespace-nowrap text-muted tabular-nums">
            套餐并发上限 {formatNumber(summary.max_analysis_concurrent_runs)} 个
          </span>
          {isConcurrencyCappedBySystem ? <ProChip tone="warning">受系统单租户并发配置约束</ProChip> : null}
        </div>

        <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
          <span className="tabular-nums">
            <ProStatusDot
              tone={summary.fairness.tenant_active > 0 ? 'success' : 'muted'}
              label={`当前活跃 ${formatNumber(summary.fairness.tenant_active)} 个`}
            />
          </span>
          {summary.fairness.tenant_queued > 0 ? (
            <ProChip tone="warning" className="tabular-nums">
              排队等待 {formatNumber(summary.fairness.tenant_queued)} 个
            </ProChip>
          ) : (
            <span className="whitespace-nowrap text-muted tabular-nums">
              排队等待 {formatNumber(summary.fairness.tenant_queued)} 个
            </span>
          )}
          {!compact ? (
            <span className="whitespace-nowrap text-muted tabular-nums">
              全局活跃 {formatNumber(summary.fairness.active_total)} /{' '}
              {formatNumber(summary.fairness.global_max_concurrent)}
              {summary.fairness.queued_total > 0 ? ` · 全局排队 ${formatNumber(summary.fairness.queued_total)}` : ''}
            </span>
          ) : null}
        </div>
      </div>
    </Card>
  )
}

export default AnalysisQuotasCard
