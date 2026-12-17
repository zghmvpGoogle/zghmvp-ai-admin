import { Button, Card } from '@heroui/react'
import { AlertTriangle, ExternalLink, Lock, ShieldAlert, Sparkles } from 'lucide-react'

import { RenderedReportBlockStatus, ReportBlockBlockType, type RenderedReportBlock } from '@/api/generated/model'
import { KpiCard } from '@/components/charts/KpiCard'
import { ProChip } from '@/components/common/ProChip'
import type { RichTextAssetFetcher } from '@/components/common/rich-text/types'
import { AuthenticatedImageFigure } from '@/features/analysis-deliverables/components/AuthenticatedImageFigure'
import { DeliverableChart } from '@/features/analysis-deliverables/components/DeliverableChart'
import { DeliverableDataTable } from '@/features/analysis-deliverables/components/DeliverableDataTable'
import { ReportRichTextView } from '@/features/analysis-deliverables/components/ReportRichText'
import {
  CONCLUSION_CATEGORY_LABELS,
  CONCLUSION_CATEGORY_TONES,
  readConclusionEvidence,
  REPORT_BLOCK_TYPE_LABELS,
} from '@/features/analysis-deliverables/reports/report-helpers'
import { extractMetricDisplay, resolveChartTypeFromConfig } from '@/features/analysis-deliverables/utils/chart-builder'

export interface RenderedBlockCardProps {
  block: RenderedReportBlock
  onOpenCanvas?: (canvasId: string) => void
  fetchAsset?: RichTextAssetFetcher
}

function readMetricSummary(metricDefinition: Record<string, unknown> | undefined) {
  const raw = metricDefinition?.metric_summary
  if (typeof raw !== 'object' || raw === null || Array.isArray(raw)) {
    return undefined
  }
  return raw as Record<string, Record<string, string | number>>
}

function readMetricColumn(metricDefinition: Record<string, unknown> | undefined): string | null {
  const raw = metricDefinition?.metric_column
  return typeof raw === 'string' && raw.trim() ? raw.trim() : null
}

export function RenderedBlockCard({ block, onOpenCanvas, fetchAsset }: RenderedBlockCardProps) {
  const title = block.title || REPORT_BLOCK_TYPE_LABELS[block.block_type]
  const conclusionEvidence =
    block.block_type === ReportBlockBlockType.ai_conclusion ? readConclusionEvidence(block.metric_definition) : null
  const isUnverified = block.status === RenderedReportBlockStatus.unverified

  return (
    <Card
      data-testid={`rendered-block-${block.block_id}`}
      className="flex min-w-0 flex-col gap-3 rounded-lg border border-separator bg-surface p-4"
    >
      <div className="flex flex-wrap items-start justify-between gap-2 border-b border-separator pb-2">
        <div className="flex min-w-0 flex-wrap items-center gap-2">
          <h3 className="text-sm font-semibold text-foreground">{title}</h3>
          <ProChip tone="default">{REPORT_BLOCK_TYPE_LABELS[block.block_type]}</ProChip>
          {block.block_type === ReportBlockBlockType.ai_conclusion && block.conclusion_category ? (
            <ProChip tone={CONCLUSION_CATEGORY_TONES[block.conclusion_category]}>
              <Sparkles className="me-1 inline size-3" aria-hidden="true" />
              {CONCLUSION_CATEGORY_LABELS[block.conclusion_category]}
            </ProChip>
          ) : null}
          {isUnverified ? (
            <ProChip tone="warning">
              <AlertTriangle className="me-1 inline size-3" aria-hidden="true" />
              人工手填未绑定计算依据
            </ProChip>
          ) : block.block_type === ReportBlockBlockType.ai_conclusion && block.canvas_id ? (
            <ProChip tone="default">人工编辑结论（附节点依据）</ProChip>
          ) : null}
          {block.canvas_version ? (
            <span className="font-mono text-[11px] text-muted tabular-nums">画布 v{block.canvas_version}</span>
          ) : null}
          {block.result_sha256 ? (
            <span className="font-mono text-[11px] text-muted" title={block.result_sha256}>
              SHA-256：{block.result_sha256.slice(0, 10)}
            </span>
          ) : null}
        </div>

        {block.canvas_id && onOpenCanvas ? (
          <Button
            type="button"
            size="sm"
            variant="ghost"
            className="h-6 px-1.5 text-xs text-link"
            onPress={() => {
              if (block.canvas_id) {
                onOpenCanvas(block.canvas_id)
              }
            }}
          >
            <span>溯源画布</span>
            <ExternalLink className="size-3" aria-hidden="true" />
          </Button>
        ) : null}
      </div>

      {block.status === 'denied' ? (
        <div
          role="status"
          data-testid={`block-denied-${block.block_id}`}
          className="flex flex-col items-center justify-center gap-2 rounded-md border border-separator bg-surface-secondary px-4 py-7 text-center"
        >
          <span
            aria-hidden="true"
            className="flex size-9 items-center justify-center rounded-md border border-separator bg-surface text-muted"
          >
            <Lock className="size-4" />
          </span>
          <p className="text-sm font-medium text-foreground">无权查看该报告块数据</p>
          <p className="max-w-md text-xs leading-relaxed text-muted">
            当前账号缺少该块所引用画布或底层数据集的访问权限，系统已隐藏其全部数据内容。
          </p>
        </div>
      ) : block.suppressed || block.status === 'suppressed' ? (
        <div
          role="status"
          data-testid={`block-suppressed-${block.block_id}`}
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
            为防止反推涉人记录，该内容块对应的明细与汇总值已按规范隐藏。
          </p>
        </div>
      ) : block.status === 'error' ? (
        <div
          role="alert"
          className="rounded-md border border-danger-border bg-danger-soft px-4 py-4 text-xs text-danger-soft-foreground"
        >
          该报告块计算异常，请检查关联画布、节点 ID 与端口配置后重试。
        </div>
      ) : block.block_type === ReportBlockBlockType.text ? (
        <ReportRichTextView content={block.content} fetchAsset={fetchAsset} testId={`rich-view-${block.block_id}`} />
      ) : block.block_type === ReportBlockBlockType.image ? (
        <AuthenticatedImageFigure
          fileId={block.image_file_id}
          alt={block.image_alt || title}
          caption={block.image_caption}
          fetchAsset={fetchAsset}
          testId={`rendered-image-${block.block_id}`}
        />
      ) : block.block_type === ReportBlockBlockType.ai_conclusion ? (
        <div className="flex flex-col gap-2.5">
          {isUnverified ? (
            <div
              role="status"
              data-testid={`block-unverified-${block.block_id}`}
              className="flex items-start gap-2 rounded-md border border-warning-border bg-warning-soft px-3 py-2 text-xs text-warning-soft-foreground"
            >
              <AlertTriangle className="mt-0.5 size-3.5 shrink-0" aria-hidden="true" />
              <span>{block.message || '人工手填未绑定计算依据：该结论未关联任何画布节点计算结果。'}</span>
            </div>
          ) : (
            <div
              data-testid={`block-manual-notice-${block.block_id}`}
              className="flex items-start gap-2 rounded-md border border-separator bg-surface-secondary px-3 py-2 text-xs text-muted"
            >
              <AlertTriangle className="mt-0.5 size-3.5 shrink-0 text-warning" aria-hidden="true" />
              <span>
                {conclusionEvidence?.notice ||
                  block.message ||
                  '以下结论正文为人工编辑文本，所附画布节点计算结果为同次运行参考依据，请独立核对。'}
              </span>
            </div>
          )}

          <div
            className={
              isUnverified
                ? 'rounded-md border border-dashed border-warning-border bg-surface-secondary p-3 text-sm leading-relaxed whitespace-pre-wrap text-foreground'
                : 'rounded-md bg-surface-secondary p-3 text-sm leading-relaxed whitespace-pre-wrap text-foreground'
            }
          >
            {block.content}
          </div>

          {!isUnverified && (conclusionEvidence?.runId || block.node_id) ? (
            <div
              data-testid={`block-conclusion-evidence-${block.block_id}`}
              className="flex flex-wrap items-center gap-x-3 gap-y-1 rounded-md border border-separator bg-surface px-3 py-2 font-mono text-[11px] text-muted"
            >
              <span className="font-sans font-semibold text-foreground">同次运行参考依据</span>
              {conclusionEvidence?.runId ? (
                <span title={conclusionEvidence.runId}>运行号：{conclusionEvidence.runId.slice(0, 8)}</span>
              ) : null}
              {block.canvas_version ? <span>画布：v{block.canvas_version}</span> : null}
              {block.node_id ? (
                <span>
                  节点端口：{block.node_id}:{block.port || conclusionEvidence?.port || 'output'}
                </span>
              ) : null}
              {conclusionEvidence && Object.keys(conclusionEvidence.parameterValues).length > 0 ? (
                <span>
                  生效参数：
                  {Object.entries(conclusionEvidence.parameterValues)
                    .map(([k, v]) => `${k}=${String(v)}`)
                    .join(', ')}
                </span>
              ) : null}
            </div>
          ) : null}

          {block.evidence_note ? (
            <div className="rounded-md border border-accent-border bg-accent-soft px-3 py-2 text-xs text-accent-soft-foreground">
              <span className="font-semibold">口径与依据说明：</span>
              <span>{block.evidence_note}</span>
            </div>
          ) : null}
        </div>
      ) : block.block_type === ReportBlockBlockType.canvas_metric ? (
        (() => {
          const metric = extractMetricDisplay({
            title,
            rows: block.rows ?? [],
            columns: block.columns ?? {},
            rowCount: block.row_count ?? 0,
            metricSummary: readMetricSummary(block.metric_definition),
            metricColumn: readMetricColumn(block.metric_definition),
          })
          if (metric.issue) {
            return (
              <div
                role="alert"
                data-testid="metric-column-invalid-notice"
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
            />
          )
        })()
      ) : block.block_type === ReportBlockBlockType.canvas_table ? (
        <DeliverableDataTable
          title={title}
          columns={block.columns ?? {}}
          rows={block.rows ?? []}
          rowCount={block.row_count}
        />
      ) : (
        <DeliverableChart
          chartType={resolveChartTypeFromConfig(block.chart_config, 'bar')}
          rows={block.rows ?? []}
          columns={block.columns ?? {}}
          chartConfig={block.chart_config}
          ariaLabel={`${title} · 报告图表`}
          minHeight={250}
        />
      )}

      {block.source_versions && block.source_versions.length > 0 ? (
        <div className="flex flex-wrap items-center gap-1.5 border-t border-separator pt-2 text-[11px] text-muted">
          <span>依赖数据源版本：</span>
          {block.source_versions.map((src, idx) => {
            const name = typeof src.name === 'string' ? src.name : `来源 ${String(idx + 1)}`
            const ver =
              typeof src.version === 'number' || typeof src.version === 'string' ? `v${String(src.version)}` : ''
            return (
              <ProChip key={`${name}-${String(idx)}`} tone="default">
                {name} {ver}
              </ProChip>
            )
          })}
        </div>
      ) : null}
    </Card>
  )
}
