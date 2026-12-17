/**
 * 公开只读分析成果查看页（P4-05 / #365）。
 *
 * 严格隔离租户壳层：不渲染任何侧栏、顶栏、租户切换器或登录态信息；
 * 直接通过 useGetPublicAnalysisShare 校验限时外链令牌，渲染已脱敏/小样本保护后的静态报告快照或只读仪表盘，
 * 并对加载态、404/403 失效态与 429 限流态提供统一安全中文提示卡片（绝不泄露内部堆栈或租户敏感信息）。
 */

import { Button, Card, Chip, Spinner } from '@heroui/react'
import { Clock, Eye, FileBarChart2, LayoutDashboard, Lock, RefreshCw, ShieldAlert, Sparkles } from 'lucide-react'

import { useCallback, useMemo } from 'react'

import {
  AnalysisShareTargetKind,
  ErrorCode,
  PublicShareDashboardWidgetStatus,
  PublicShareReportBlockStatus,
  ReportBlockBlockType,
  ReportBlockConclusionCategory,
  type PublicAnalysisShareResponse,
  type PublicShareDashboardWidget,
  type PublicShareReportBlock,
  type ReportBrandStyle,
  type Scalar,
} from '@/api/generated/model'
import { useGetPublicAnalysisShare } from '@/api/generated/react-query/analysis/analysis'
import { KpiCard } from '@/components/charts/KpiCard'
import { ProChip } from '@/components/common/ProChip'
import type { RichTextAssetFetcher } from '@/components/common/rich-text/types'
import { AuthenticatedImageFigure } from '@/features/analysis-deliverables/components/AuthenticatedImageFigure'
import { DeliverableChart } from '@/features/analysis-deliverables/components/DeliverableChart'
import { DeliverableDataTable } from '@/features/analysis-deliverables/components/DeliverableDataTable'
import { ReportBrandBanner, ReportBrandFooter } from '@/features/analysis-deliverables/components/ReportBrandBanner'
import { ReportRichTextView } from '@/features/analysis-deliverables/components/ReportRichText'
import { getGridColSpanClass } from '@/features/analysis-deliverables/dashboards/dashboard-helpers'
import {
  CONCLUSION_CATEGORY_LABELS,
  CONCLUSION_CATEGORY_TONES,
  REPORT_BLOCK_TYPE_LABELS,
  type NonNullConclusionCategory,
} from '@/features/analysis-deliverables/reports/report-helpers'
import {
  extractMetricDisplay,
  resolveChartTypeFromConfig,
  type DeliverableRow,
} from '@/features/analysis-deliverables/utils/chart-builder'
import { ApiError } from '@/lib/api-client'
import { EMPTY_DISPLAY, formatDateTime, formatNumber, formatRemainingDuration } from '@/lib/format'

export interface PublicShareViewerPageProps {
  tenantCode: string
  token: string
  embed?: boolean
}

const VALID_CONCLUSION_CATEGORIES = new Set<string>(Object.values(ReportBlockConclusionCategory))

function isConclusionCategory(value: string | null | undefined): value is NonNullConclusionCategory {
  return typeof value === 'string' && VALID_CONCLUSION_CATEGORIES.has(value)
}

function resolveBlockTypeLabel(blockType: string): string {
  switch (blockType) {
    case ReportBlockBlockType.text:
    case ReportBlockBlockType.image:
    case ReportBlockBlockType.canvas_chart:
    case ReportBlockBlockType.canvas_table:
    case ReportBlockBlockType.canvas_metric:
    case ReportBlockBlockType.ai_conclusion:
      return REPORT_BLOCK_TYPE_LABELS[blockType]
    case 'metric':
    case 'kpi':
      return '核心指标'
    case 'table':
      return '数据表'
    case 'chart':
      return '数据图表'
    default:
      return '内容块'
  }
}

function resolveWidgetTypeLabel(widgetType: string): string {
  switch (widgetType) {
    case 'metric':
    case 'kpi':
      return 'KPI 指标'
    case 'table':
      return '数据表格'
    case 'chart':
      return '数据图表'
    case 'text':
      return '说明文本'
    default:
      return '组件'
  }
}

function toScalarCell(value: unknown): Scalar | null {
  if (value === null || value === undefined) {
    return null
  }
  if (typeof value === 'string' || typeof value === 'number' || typeof value === 'boolean') {
    return value
  }
  try {
    return JSON.stringify(value)
  } catch {
    return EMPTY_DISPLAY
  }
}

function normalizeRows(rows: ReadonlyArray<Record<string, unknown>> | undefined): DeliverableRow[] {
  if (!rows || rows.length === 0) {
    return []
  }
  return rows.map((row) => {
    const out: DeliverableRow = {}
    for (const [key, val] of Object.entries(row)) {
      out[key] = toScalarCell(val)
    }
    return out
  })
}

function isPlainRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function readMetricSummary(
  metricDefinition: Record<string, unknown> | undefined,
): Record<string, Record<string, string | number>> | undefined {
  const raw = metricDefinition?.metric_summary
  if (!isPlainRecord(raw)) {
    return undefined
  }
  const result: Record<string, Record<string, string | number>> = {}
  for (const [col, stats] of Object.entries(raw)) {
    if (!isPlainRecord(stats)) {
      continue
    }
    const colStats: Record<string, string | number> = {}
    for (const [statKey, statVal] of Object.entries(stats)) {
      if (typeof statVal === 'string' || typeof statVal === 'number') {
        colStats[statKey] = statVal
      }
    }
    result[col] = colStats
  }
  return result
}

function readMetricColumn(metricDefinition: Record<string, unknown> | undefined): string | null {
  const raw = metricDefinition?.metric_column
  return typeof raw === 'string' && raw.trim() ? raw.trim() : null
}

interface PublicShareErrorDisplay {
  badge: string
  badgeColor: 'danger' | 'warning' | 'default'
  title: string
  description: string
  canRetry: boolean
}

function classifyPublicShareError(error: unknown): PublicShareErrorDisplay {
  if (error instanceof ApiError) {
    if (error.status === 429 || error.code === ErrorCode.RATE_LIMITED) {
      return {
        badge: '访问频率受限',
        badgeColor: 'warning',
        title: '访问过于频繁，请稍后再试',
        description: '当前公开只读链接已触发访问频率保护机制，请稍等片刻后刷新页面重新查看。',
        canRetry: true,
      }
    }
    if (error.status === 403 || error.code === ErrorCode.PERMISSION_DENIED) {
      return {
        badge: '权限失效',
        badgeColor: 'danger',
        title: '当前分享链接暂不可访问',
        description: '该外链对应的外部只读分享或受控嵌入策略未开启、已关闭，或当前访问来源未在允许白名单内。',
        canRetry: false,
      }
    }
    if (error.status === 404 || error.code === ErrorCode.NOT_FOUND) {
      return {
        badge: '链接不可用',
        badgeColor: 'danger',
        title: '分享链接不存在或已失效',
        description:
          '该公开只读链接可能已被撤销、已超过有效期、已达到最大访问次数或链接地址无效。如需继续查看，请联系分享方重新生成。',
        canRetry: false,
      }
    }
  }

  return {
    badge: '加载异常',
    badgeColor: 'warning',
    title: '暂时无法加载只读分析内容',
    description: '服务暂时繁忙或网络波动，请点击下方按钮重试。',
    canRetry: true,
  }
}

function SuppressedProtectionNotice({ testId, targetName }: { testId: string; targetName: string }) {
  return (
    <div
      role="status"
      data-testid={testId}
      className="flex flex-col items-center justify-center gap-2 rounded-md border border-warning-border bg-warning-soft px-4 py-7 text-center"
    >
      <span
        aria-hidden="true"
        className="flex size-9 items-center justify-center rounded-md border border-warning-border bg-surface text-warning-soft-foreground"
      >
        <ShieldAlert className="size-4" />
      </span>
      <p className="text-sm font-medium text-warning-soft-foreground">已触发小样本保护</p>
      <p className="max-w-md text-xs leading-relaxed text-warning-soft-foreground">
        为防止反推涉人记录，{targetName}对应的明细与汇总数据已按保护规范隐藏，不展示被抑制数据。
      </p>
    </div>
  )
}

function MaskedUnavailableNotice({ testId, variant }: { testId: string; variant: 'denied' | 'error' }) {
  return (
    <div
      role={variant === 'error' ? 'alert' : 'status'}
      data-testid={testId}
      className={`flex flex-col items-center justify-center gap-2 rounded-md border px-4 py-7 text-center ${
        variant === 'error'
          ? 'border-danger-border bg-danger-soft text-danger-soft-foreground'
          : 'border-separator bg-surface-secondary text-muted'
      }`}
    >
      <span
        aria-hidden="true"
        className="flex size-9 items-center justify-center rounded-md border border-separator bg-surface text-muted"
      >
        {variant === 'denied' ? <Lock className="size-4" /> : <ShieldAlert className="size-4" />}
      </span>
      <p className="text-sm font-medium text-foreground">
        {variant === 'denied' ? '该内容受限已脱敏隐藏' : '该内容暂时无法展示'}
      </p>
      <p className="max-w-md text-xs leading-relaxed text-muted">
        {variant === 'denied'
          ? '关联数据范围受访问策略约束，系统已自动隐藏全部受限数据。'
          : '数据渲染暂时不可用，请稍后刷新页面重试。'}
      </p>
    </div>
  )
}

function parsePublicBrandStyle(raw: Record<string, unknown> | null | undefined): ReportBrandStyle | null {
  if (!isPlainRecord(raw)) {
    return null
  }
  const preset =
    raw.theme_preset === 'classic' || raw.theme_preset === 'executive' || raw.theme_preset === 'minimal'
      ? raw.theme_preset
      : undefined
  return {
    header_title: typeof raw.header_title === 'string' ? raw.header_title : null,
    header_subtitle: typeof raw.header_subtitle === 'string' ? raw.header_subtitle : null,
    footer_text: typeof raw.footer_text === 'string' ? raw.footer_text : null,
    accent_color: typeof raw.accent_color === 'string' ? raw.accent_color : undefined,
    header_bg_color: typeof raw.header_bg_color === 'string' ? raw.header_bg_color : undefined,
    theme_preset: preset,
    logo_file_id: typeof raw.logo_file_id === 'string' ? raw.logo_file_id : null,
  }
}

function PublicReportBlockCard({
  block,
  fetchAsset,
}: {
  block: PublicShareReportBlock
  fetchAsset?: RichTextAssetFetcher
}) {
  const title = block.title?.trim() || resolveBlockTypeLabel(block.block_type)
  const runtimeStatus: string = block.status
  const isSuppressed = block.suppressed === true || block.status === PublicShareReportBlockStatus.suppressed
  const isUnverified = block.status === PublicShareReportBlockStatus.unverified
  const normalizedRows = normalizeRows(block.rows)
  const columns = block.columns ?? {}

  return (
    <Card
      data-testid={`public-report-block-${block.block_id}`}
      className="flex min-w-0 flex-col gap-3 rounded-lg border border-separator bg-surface p-4"
    >
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-separator pb-2">
        <div className="flex min-w-0 flex-wrap items-center gap-2">
          <h2 className="text-sm font-semibold text-foreground">{title}</h2>
          <ProChip tone="default">{resolveBlockTypeLabel(block.block_type)}</ProChip>
          {block.block_type === ReportBlockBlockType.ai_conclusion &&
          isConclusionCategory(block.conclusion_category) ? (
            <ProChip tone={CONCLUSION_CATEGORY_TONES[block.conclusion_category]}>
              <Sparkles className="me-1 inline size-3" aria-hidden="true" />
              {CONCLUSION_CATEGORY_LABELS[block.conclusion_category]}
            </ProChip>
          ) : null}
          {isUnverified ? (
            <ProChip tone="warning">人工手填未绑定计算依据</ProChip>
          ) : block.block_type === ReportBlockBlockType.ai_conclusion ? (
            <ProChip tone="default">人工编辑结论</ProChip>
          ) : null}
        </div>
      </div>

      {isSuppressed ? (
        <SuppressedProtectionNotice testId={`public-report-block-suppressed-${block.block_id}`} targetName="该报告块" />
      ) : runtimeStatus === 'denied' ? (
        <MaskedUnavailableNotice testId={`public-report-block-denied-${block.block_id}`} variant="denied" />
      ) : runtimeStatus === 'error' ? (
        <MaskedUnavailableNotice testId={`public-report-block-error-${block.block_id}`} variant="error" />
      ) : block.block_type === ReportBlockBlockType.text ? (
        <ReportRichTextView
          content={block.content}
          fetchAsset={fetchAsset}
          testId={`public-report-text-${block.block_id}`}
        />
      ) : block.block_type === ReportBlockBlockType.image ? (
        <AuthenticatedImageFigure
          fileId={block.image_file_id}
          alt={block.image_alt || title}
          caption={block.image_caption}
          fetchAsset={fetchAsset}
          testId={`public-report-image-${block.block_id}`}
        />
      ) : block.block_type === ReportBlockBlockType.ai_conclusion ? (
        <div className="flex flex-col gap-2.5">
          {isUnverified ? (
            <div
              role="status"
              data-testid={`public-report-block-unverified-${block.block_id}`}
              className="rounded-md border border-warning-border bg-warning-soft px-3 py-2 text-xs text-warning-soft-foreground"
            >
              {block.message || '人工手填未绑定计算依据：该结论为人工定性判断，未关联画布节点计算结果。'}
            </div>
          ) : block.message ? (
            <div className="rounded-md border border-separator bg-surface-secondary px-3 py-2 text-xs text-muted">
              {block.message}
            </div>
          ) : null}
          <div className="rounded-md bg-surface-secondary p-3 text-sm leading-relaxed whitespace-pre-wrap text-foreground">
            {block.content || EMPTY_DISPLAY}
          </div>
          {block.evidence_note ? (
            <div className="rounded-md border border-accent-border bg-accent-soft px-3 py-2 text-xs text-accent-soft-foreground">
              <span className="font-semibold">口径与依据说明：</span>
              <span>{block.evidence_note}</span>
            </div>
          ) : null}
        </div>
      ) : block.block_type === ReportBlockBlockType.canvas_metric ||
        block.block_type === 'metric' ||
        block.block_type === 'kpi' ? (
        (() => {
          const metric = extractMetricDisplay({
            title,
            rows: normalizedRows,
            columns,
            rowCount: block.row_count ?? normalizedRows.length,
            metricSummary: readMetricSummary(block.metric_definition),
            metricColumn: readMetricColumn(block.metric_definition),
          })
          if (metric.issue) {
            return (
              <div
                role="alert"
                data-testid={`public-report-kpi-invalid-${block.block_id}`}
                className="flex flex-col gap-1 rounded-md border border-warning-border bg-warning-soft px-3 py-2.5 text-xs text-warning-soft-foreground"
              >
                <span className="font-semibold">{metric.label}</span>
                <span>{metric.issue}</span>
              </div>
            )
          }
          return (
            <KpiCard
              label={metric.label}
              value={metric.value}
              description={
                metric.secondaryStats.length > 0
                  ? metric.secondaryStats.map((s) => `${s.label} ${s.value}`).join(' · ')
                  : undefined
              }
              className="border-0 p-1 shadow-none"
              data-testid={`public-report-kpi-${block.block_id}`}
            />
          )
        })()
      ) : block.block_type === ReportBlockBlockType.canvas_table || block.block_type === 'table' ? (
        <DeliverableDataTable title={title} columns={columns} rows={normalizedRows} rowCount={block.row_count} />
      ) : block.block_type === ReportBlockBlockType.canvas_chart || block.block_type === 'chart' ? (
        <DeliverableChart
          chartType={resolveChartTypeFromConfig(block.chart_config, 'bar')}
          rows={normalizedRows}
          columns={columns}
          chartConfig={block.chart_config}
          ariaLabel={`${title} · 公开只读图表`}
          minHeight={240}
        />
      ) : normalizedRows.length > 0 ? (
        <DeliverableDataTable title={title} columns={columns} rows={normalizedRows} rowCount={block.row_count} />
      ) : (
        <ReportRichTextView
          content={block.content}
          fetchAsset={fetchAsset}
          testId={`public-report-text-${block.block_id}`}
        />
      )}
    </Card>
  )
}

function PublicDashboardWidgetCard({ widget }: { widget: PublicShareDashboardWidget }) {
  const runtimeStatus: string = widget.status
  const isSuppressed = widget.suppressed === true || widget.status === PublicShareDashboardWidgetStatus.suppressed
  const normalizedRows = normalizeRows(widget.rows)
  const columns = widget.columns ?? {}
  const colSpanClass = getGridColSpanClass(widget.position?.w)

  return (
    <div className={`${colSpanClass} min-w-0`}>
      <Card
        data-testid={`public-dashboard-widget-${widget.widget_id}`}
        className="flex h-full min-w-0 flex-col gap-3 rounded-lg border border-separator bg-surface p-4"
      >
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-separator pb-2">
          <div className="flex min-w-0 flex-wrap items-center gap-2">
            <h2 className="truncate text-sm font-semibold text-foreground">{widget.title}</h2>
            <ProChip tone="default">{resolveWidgetTypeLabel(widget.widget_type)}</ProChip>
          </div>
          {widget.truncated && !isSuppressed && runtimeStatus === 'ok' ? (
            <ProChip tone="warning">已截断展示</ProChip>
          ) : null}
        </div>

        {isSuppressed ? (
          <SuppressedProtectionNotice
            testId={`public-widget-suppressed-${widget.widget_id}`}
            targetName="该仪表盘组件"
          />
        ) : runtimeStatus === 'denied' ? (
          <MaskedUnavailableNotice testId={`public-widget-denied-${widget.widget_id}`} variant="denied" />
        ) : runtimeStatus === 'error' ? (
          <MaskedUnavailableNotice testId={`public-widget-error-${widget.widget_id}`} variant="error" />
        ) : widget.widget_type === 'text' ? (
          <div className="rounded-md bg-surface-secondary p-3 text-sm leading-relaxed whitespace-pre-wrap text-foreground">
            {widget.text_content?.trim() || EMPTY_DISPLAY}
          </div>
        ) : widget.widget_type === 'metric' || widget.widget_type === 'kpi' ? (
          (() => {
            const metric = extractMetricDisplay({
              title: widget.title,
              rows: normalizedRows,
              columns,
              rowCount: widget.row_count ?? normalizedRows.length,
              metricSummary: widget.metric_summary,
            })
            if (metric.issue) {
              return (
                <div
                  role="alert"
                  data-testid={`public-widget-kpi-invalid-${widget.widget_id}`}
                  className="flex flex-col gap-1 rounded-md border border-warning-border bg-warning-soft px-3 py-2.5 text-xs text-warning-soft-foreground"
                >
                  <span className="font-semibold">{metric.label}</span>
                  <span>{metric.issue}</span>
                </div>
              )
            }
            return (
              <KpiCard
                label={metric.label}
                value={metric.value}
                description={
                  metric.secondaryStats.length > 0
                    ? metric.secondaryStats.map((s) => `${s.label} ${s.value}`).join(' · ')
                    : undefined
                }
                className="border-0 p-1 shadow-none"
                data-testid={`public-widget-kpi-${widget.widget_id}`}
              />
            )
          })()
        ) : widget.widget_type === 'table' ? (
          <DeliverableDataTable
            title={widget.title}
            columns={columns}
            rows={normalizedRows}
            rowCount={widget.row_count}
            truncated={widget.truncated}
          />
        ) : widget.widget_type === 'chart' ? (
          <DeliverableChart
            chartType={resolveChartTypeFromConfig(widget.chart_config, 'bar')}
            rows={normalizedRows}
            columns={columns}
            chartConfig={widget.chart_config}
            ariaLabel={`${widget.title} · 公开只读图表`}
            minHeight={240}
          />
        ) : normalizedRows.length > 0 ? (
          <DeliverableDataTable
            title={widget.title}
            columns={columns}
            rows={normalizedRows}
            rowCount={widget.row_count}
            truncated={widget.truncated}
          />
        ) : (
          <p className="text-xs text-muted">{widget.text_content?.trim() || '暂无可展示数据。'}</p>
        )}
      </Card>
    </div>
  )
}

function PublicShareHeader({ payload, embed }: { payload: PublicAnalysisShareResponse; embed: boolean }) {
  const isReport = payload.target_kind === AnalysisShareTargetKind.report_snapshot

  return (
    <header
      data-testid="public-share-header"
      className={`flex flex-col gap-3 rounded-lg border border-separator bg-surface ${embed ? 'p-3.5' : 'p-5'}`}
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <span
            aria-hidden="true"
            className="inline-flex size-7 items-center justify-center rounded-md bg-accent-soft text-accent-soft-foreground"
          >
            {isReport ? <FileBarChart2 className="size-4" /> : <LayoutDashboard className="size-4" />}
          </span>
          <Chip size="sm" variant="soft" color="accent">
            公开只读分享
          </Chip>
          <Chip size="sm" variant="soft">
            {isReport ? '静态报告快照' : '只读仪表盘'}
          </Chip>
          {embed ? (
            <Chip size="sm" variant="soft">
              受控嵌入视图
            </Chip>
          ) : null}
        </div>
        <Chip size="sm" variant="soft" className="tabular-nums">
          版本 v{formatNumber(payload.target_version)}
        </Chip>
      </div>

      <h1 className={`${embed ? 'text-base' : 'text-lg'} font-semibold tracking-tight text-foreground`}>
        {payload.title}
      </h1>

      <div className="flex flex-wrap items-center gap-x-4 gap-y-1.5 text-xs text-muted tabular-nums">
        <span className="inline-flex items-center gap-1">
          <Clock className="size-3.5 shrink-0" aria-hidden="true" />
          <span>生成时间：{formatDateTime(payload.generated_at)}</span>
        </span>
        <span className="inline-flex items-center gap-1" data-testid="public-share-expiry">
          <Clock className="size-3.5 shrink-0" aria-hidden="true" />
          <span>
            有效期至：{formatDateTime(payload.expires_at)}（{formatRemainingDuration(payload.expires_at)}）
          </span>
        </span>
        <span className="inline-flex items-center gap-1">
          <Eye className="size-3.5 shrink-0" aria-hidden="true" />
          <span>
            已访问 {formatNumber(payload.view_count)}
            {payload.max_views != null ? ` / ${formatNumber(payload.max_views)}` : ''} 次
          </span>
        </span>
      </div>
    </header>
  )
}

export function PublicShareViewerPage({ tenantCode, token, embed = false }: PublicShareViewerPageProps) {
  const shareQuery = useGetPublicAnalysisShare(tenantCode, token, embed ? { embed: true } : undefined, {
    query: {
      enabled: Boolean(tenantCode && token),
      retry: false,
    },
  })

  const payload = shareQuery.data?.status === 200 ? shareQuery.data.data : null
  const inlineImages = payload?.inline_images

  const fetchPublicImage = useCallback<RichTextAssetFetcher>(
    (fileId, signal) => {
      if (signal?.aborted) {
        return Promise.reject(new Error('图片加载已取消'))
      }
      const entry = inlineImages?.[fileId]
      if (!entry?.data_base64) {
        return Promise.reject(new Error('该受控图片超出公开内联体积上限或未包含于当前快照'))
      }
      const binary = atob(entry.data_base64)
      const bytes = new Uint8Array(binary.length)
      for (let i = 0; i < binary.length; i += 1) {
        bytes[i] = binary.charCodeAt(i)
      }
      return Promise.resolve(new Blob([bytes], { type: entry.content_type }))
    },
    [inlineImages],
  )
  const publicAssetFetcher = payload ? fetchPublicImage : undefined
  const frozenBrandStyle = useMemo(
    () => parsePublicBrandStyle(payload?.brand_style as Record<string, unknown> | null | undefined),
    [payload?.brand_style],
  )

  const containerClass = embed
    ? 'min-h-screen bg-background p-3 text-foreground sm:p-4'
    : 'min-h-screen bg-background px-4 py-6 text-foreground sm:px-6 sm:py-8'

  if (!tenantCode || !token) {
    return (
      <main className={containerClass} data-testid="public-share-viewer-page">
        <div className="mx-auto max-w-xl pt-10">
          <Card
            role="alert"
            data-testid="public-share-error-card"
            className="flex flex-col items-center gap-3 rounded-lg border border-separator bg-surface p-8 text-center"
          >
            <Chip size="sm" variant="soft" color="danger">
              链接不可用
            </Chip>
            <h1 className="text-base font-semibold text-foreground">分享链接不存在或已失效</h1>
            <p className="text-xs leading-relaxed text-muted">
              当前访问地址缺少必要的分享凭证参数，请联系分享方核对链接后重新打开。
            </p>
          </Card>
        </div>
      </main>
    )
  }

  if (shareQuery.isLoading) {
    return (
      <main className={containerClass} data-testid="public-share-viewer-page">
        <div className="mx-auto max-w-xl pt-12">
          <Card
            role="status"
            data-testid="public-share-loading-card"
            className="flex flex-col items-center gap-3 rounded-lg border border-separator bg-surface p-8 text-center"
          >
            <Spinner size="md" />
            <p className="text-sm font-medium text-foreground">正在加载公开只读分析内容…</p>
            <p className="text-xs text-muted">系统正在校验外链有效期与脱敏保护策略，请稍候。</p>
          </Card>
        </div>
      </main>
    )
  }

  if (shareQuery.isError || !payload) {
    const errInfo = classifyPublicShareError(shareQuery.error)
    return (
      <main className={containerClass} data-testid="public-share-viewer-page">
        <div className="mx-auto max-w-xl pt-10">
          <Card
            role="alert"
            data-testid="public-share-error-card"
            className="flex flex-col items-center gap-3 rounded-lg border border-separator bg-surface p-8 text-center"
          >
            <span
              aria-hidden="true"
              className="flex size-11 items-center justify-center rounded-md border border-separator bg-surface-secondary text-muted"
            >
              <Lock className="size-5" />
            </span>
            <Chip size="sm" variant="soft" color={errInfo.badgeColor}>
              {errInfo.badge}
            </Chip>
            <h1 className="text-base font-semibold text-foreground">{errInfo.title}</h1>
            <p className="max-w-md text-xs leading-relaxed text-muted">{errInfo.description}</p>
            {errInfo.canRetry ? (
              <Button
                size="sm"
                variant="outline"
                onPress={() => {
                  void shareQuery.refetch()
                }}
              >
                <RefreshCw className="size-3.5" aria-hidden="true" />
                重新加载
              </Button>
            ) : null}
          </Card>
        </div>
      </main>
    )
  }

  const reportBlocks = payload.report_blocks ?? []
  const dashboardWidgets = payload.dashboard_widgets ?? []

  return (
    <main className={containerClass} data-testid="public-share-viewer-page">
      <div className={embed ? 'flex flex-col gap-3' : 'mx-auto flex max-w-6xl flex-col gap-4'}>
        <PublicShareHeader payload={payload} embed={embed} />

        {payload.target_kind === AnalysisShareTargetKind.report_snapshot ? (
          <>
            <ReportBrandBanner
              brandStyle={frozenBrandStyle}
              fetchLogoAsset={publicAssetFetcher}
              testId="public-share-brand-banner"
            />
            {reportBlocks.length === 0 ? (
              <Card className="rounded-lg border border-separator bg-surface p-8 text-center text-xs text-muted">
                该静态报告快照暂无可展示的内容块。
              </Card>
            ) : (
              <section aria-label="静态报告快照内容" className="grid gap-4" data-testid="public-report-blocks-section">
                {reportBlocks.map((block) => (
                  <PublicReportBlockCard key={block.block_id} block={block} fetchAsset={publicAssetFetcher} />
                ))}
              </section>
            )}
            <ReportBrandFooter brandStyle={frozenBrandStyle} testId="public-share-brand-footer" />
          </>
        ) : dashboardWidgets.length === 0 ? (
          <Card className="rounded-lg border border-separator bg-surface p-8 text-center text-xs text-muted">
            该只读仪表盘暂无可展示的组件。
          </Card>
        ) : (
          <section
            aria-label="只读仪表盘内容"
            className="grid grid-cols-12 gap-4"
            data-testid="public-dashboard-widgets-section"
          >
            {dashboardWidgets.map((widget) => (
              <PublicDashboardWidgetCard key={widget.widget_id} widget={widget} />
            ))}
          </section>
        )}

        <footer className="border-t border-separator pt-3 text-center text-[11px] text-muted">
          本页面为受控限时只读分享视图，已剥离内部系统元数据并遵循小样本保护规范。
        </footer>
      </div>
    </main>
  )
}

export default PublicShareViewerPage
