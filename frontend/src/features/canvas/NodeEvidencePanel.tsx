import { Button, Card, Chip } from '@heroui/react'
import { AlertTriangle, CheckCircle2, ChevronDown, ChevronUp, Database, FileCode2, Info } from 'lucide-react'
import { useState } from 'react'
import { formatNumber } from '@/lib/format'
import type { PortResult } from './model'

export type ExecutionMode = 'full' | 'sample_preview' | 'schema_only'

export type SourceEvidenceKind = 'employees' | 'departments' | 'external' | 'file' | 'derived' | 'excel'

export interface SourceVersionRef {
  dataset_id?: string | null
  name: string
  kind: SourceEvidenceKind
  version?: number | null
  input_version?: number | null
  snapshot_reproducible?: boolean
  reproducibility_note?: string | null
}

export interface NodeEvidence {
  run_id: string
  node_id: string
  node_type: string
  execution_mode: ExecutionMode
  is_sample: boolean
  sample_limitation?: string | null
  input_row_counts?: Record<string, number>
  output_row_count: number
  row_delta?: number | null
  truncated?: boolean
  source_versions?: SourceVersionRef[]
  formula_or_metric_summary?: string[]
  plan_digest?: string | null
  canvas_version?: number | null
  rule_versions?: Record<string, Array<number | null>>
}

export type PortResultWithEvidence = PortResult & {
  node_evidence?: NodeEvidence | null
}

export function extractNodeEvidence(result?: PortResultWithEvidence): NodeEvidence | null {
  return result?.node_evidence ?? null
}

const SOURCE_KIND_LABELS: Record<SourceEvidenceKind, string> = {
  employees: '员工组织视图',
  departments: '部门组织视图',
  external: '实时只读外部库表',
  file: '持久文件数据集',
  derived: '显式派生数据集',
  excel: '临时本地表格',
}

function formatPortName(portKey: string): string {
  if (portKey === 'main') return '上游输入'
  if (portKey === 'left') return '左表'
  if (portKey === 'right') return '右表'
  if (portKey === 'source') return '来源总计'
  const unionMatch = /^main\[(\d+)\]$/.exec(portKey)
  if (unionMatch?.[1]) {
    return `追加表 ${formatNumber(Number(unionMatch[1]) + 1)}`
  }
  return portKey
}

function formatRowDelta(delta: number): string {
  if (delta < 0) return `-${formatNumber(Math.abs(delta))} 行`
  if (delta > 0) return `+${formatNumber(delta)} 行`
  return '0 行变化'
}

interface ModeBadge {
  color: 'success' | 'warning' | 'default'
  label: string
  kind: 'full' | 'warning' | 'schema'
}

function resolveModeBadge(evidence: NodeEvidence, displayedRows?: number): ModeBadge {
  const shown = displayedRows ?? evidence.output_row_count
  if (evidence.execution_mode === 'schema_only') {
    return { color: 'default', label: '仅结构推导（未计算业务行）', kind: 'schema' }
  }
  if (evidence.execution_mode === 'sample_preview') {
    return {
      color: 'warning',
      label: `样本预览（仅前 ${formatNumber(shown)} 行，不可作全量结论）`,
      kind: 'warning',
    }
  }
  if (evidence.is_sample || evidence.truncated) {
    return {
      color: 'warning',
      label: `全量计算 · 仅展示前 ${formatNumber(shown)} 行样本（共 ${formatNumber(evidence.output_row_count)} 行）`,
      kind: 'warning',
    }
  }
  return { color: 'success', label: '全量计算结果', kind: 'full' }
}

function ModeIcon({ kind }: { kind: ModeBadge['kind'] }) {
  if (kind === 'full') return <CheckCircle2 size={12} aria-hidden />
  if (kind === 'warning') return <AlertTriangle size={12} aria-hidden />
  return <Info size={12} aria-hidden />
}

export interface NodeEvidencePanelProps {
  evidence: NodeEvidence
  displayedRows?: number
  compact?: boolean
}

export function NodeEvidencePanel({ evidence, displayedRows, compact = false }: NodeEvidencePanelProps) {
  const [expanded, setExpanded] = useState(!compact)
  const badge = resolveModeBadge(evidence, displayedRows)
  const inputEntries = Object.entries(evidence.input_row_counts ?? {})
  const sources = evidence.source_versions ?? []
  const summaries = evidence.formula_or_metric_summary ?? []
  const ruleEntries = Object.entries(evidence.rule_versions ?? {})
  const showRowStats = evidence.execution_mode !== 'schema_only'
  const showSampleWarning = Boolean(evidence.sample_limitation || evidence.is_sample || evidence.truncated)
  const limitationText =
    evidence.sample_limitation ??
    (evidence.execution_mode === 'sample_preview'
      ? '当前为样本预览结果，不可作为全量计算结论。'
      : '当前展示行已截断，不可仅凭展示样本作全量结论。')

  const rowFlowText = showRowStats
    ? inputEntries.length > 0
      ? `${inputEntries.map(([port, count]) => `${formatPortName(port)} ${formatNumber(count)} 行`).join(' · ')} → 输出 ${formatNumber(evidence.output_row_count)} 行`
      : `输出 ${formatNumber(evidence.output_row_count)} 行`
    : '仅输出列结构，未统计业务行数'

  if (compact && !expanded) {
    return (
      <section
        aria-label="节点计算依据"
        className="flex shrink-0 flex-col gap-1.5 border-b border-separator bg-surface-secondary/60 px-3 py-2 text-xs"
      >
        <div className="flex flex-wrap items-center gap-2">
          <Chip size="sm" variant="soft" color={badge.color} className="whitespace-nowrap">
            <ModeIcon kind={badge.kind} />
            <Chip.Label>{badge.label}</Chip.Label>
          </Chip>
          <span className="text-foreground tabular-nums">{rowFlowText}</span>
          {showRowStats && evidence.row_delta != null && (
            <Chip
              size="sm"
              variant="soft"
              color={evidence.row_delta < 0 ? 'warning' : evidence.row_delta > 0 ? 'accent' : 'default'}
              className="tabular-nums"
            >
              <Chip.Label>{formatRowDelta(evidence.row_delta)}</Chip.Label>
            </Chip>
          )}
          <Button
            size="sm"
            variant="ghost"
            className="ms-auto h-6 px-2 text-xs"
            aria-expanded={false}
            onPress={() => {
              setExpanded(true)
            }}
          >
            展开计算依据
            <ChevronDown size={13} aria-hidden />
          </Button>
        </div>
        {showSampleWarning && (
          <p
            role="note"
            className="rounded-md border border-warning-border bg-warning-soft px-2.5 py-1 text-xs text-warning-soft-foreground"
          >
            {limitationText}
          </p>
        )}
      </section>
    )
  }

  return (
    <section aria-label="节点计算依据" className={compact ? 'shrink-0 border-b border-separator p-2.5' : 'mt-2'}>
      <Card className="rounded-lg border border-separator bg-surface p-3 shadow-none">
        <Card.Header className="flex flex-row flex-wrap items-center gap-2 p-0">
          <Card.Title className="text-xs font-semibold text-foreground">节点计算依据</Card.Title>
          <Chip size="sm" variant="soft" color={badge.color} className="whitespace-nowrap">
            <ModeIcon kind={badge.kind} />
            <Chip.Label>{badge.label}</Chip.Label>
          </Chip>
          {showRowStats && evidence.row_delta != null && (
            <Chip
              size="sm"
              variant="soft"
              color={evidence.row_delta < 0 ? 'warning' : evidence.row_delta > 0 ? 'accent' : 'default'}
              className="tabular-nums"
            >
              <Chip.Label>{formatRowDelta(evidence.row_delta)}</Chip.Label>
            </Chip>
          )}
          {compact && (
            <Button
              size="sm"
              variant="ghost"
              className="ms-auto h-6 px-2 text-xs"
              aria-expanded={true}
              onPress={() => {
                setExpanded(false)
              }}
            >
              收起计算依据
              <ChevronUp size={13} aria-hidden />
            </Button>
          )}
        </Card.Header>

        <Card.Content className="mt-2.5 flex flex-col gap-2.5 p-0 text-xs">
          {showSampleWarning && (
            <div
              role="note"
              className="flex items-start gap-2 rounded-md border border-warning-border bg-warning-soft px-2.5 py-2 text-warning-soft-foreground"
            >
              <AlertTriangle size={14} className="mt-0.5 shrink-0" aria-hidden />
              <p className="leading-relaxed">{limitationText}</p>
            </div>
          )}

          <div className="flex flex-wrap items-center gap-x-4 gap-y-1 rounded-md border border-separator bg-surface-secondary px-2.5 py-2 tabular-nums">
            <span className="font-medium text-foreground">{rowFlowText}</span>
            {evidence.truncated && displayedRows != null && displayedRows < evidence.output_row_count && (
              <span className="text-muted">
                底层计算共 {formatNumber(evidence.output_row_count)} 行 · 当前展示 {formatNumber(displayedRows)} 行
              </span>
            )}
          </div>

          {sources.length > 0 && (
            <div className="flex flex-col gap-1.5">
              <div className="flex items-center gap-1.5 font-medium text-muted">
                <Database size={12} aria-hidden />
                <span>数据来源与版本</span>
              </div>
              <ul className="flex flex-col gap-1.5">
                {sources.map((src, idx) => {
                  const key = src.dataset_id ?? `${src.kind}-${src.name}-${String(idx)}`
                  const reproducible = src.snapshot_reproducible !== false
                  return (
                    <li
                      key={key}
                      className="flex flex-col gap-1 rounded-md border border-separator bg-surface-secondary/50 px-2.5 py-1.5"
                    >
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span className="font-medium text-foreground">{src.name}</span>
                        <Chip size="sm" variant="soft" color="default">
                          <Chip.Label>{SOURCE_KIND_LABELS[src.kind]}</Chip.Label>
                        </Chip>
                        {src.version != null && (
                          <Chip size="sm" variant="soft" color="default" className="tabular-nums">
                            <Chip.Label>版本 v{formatNumber(src.version)}</Chip.Label>
                          </Chip>
                        )}
                        {src.input_version != null && (
                          <Chip size="sm" variant="soft" color="accent" className="tabular-nums">
                            <Chip.Label>输入版本 v{formatNumber(src.input_version)}</Chip.Label>
                          </Chip>
                        )}
                        {!reproducible && (
                          <Chip size="sm" variant="soft" color="warning">
                            <Chip.Label>实时来源 · 未保存快照</Chip.Label>
                          </Chip>
                        )}
                      </div>
                      {src.reproducibility_note && (
                        <p className={reproducible ? 'text-muted' : 'text-warning-soft-foreground'}>
                          {src.reproducibility_note}
                        </p>
                      )}
                    </li>
                  )
                })}
              </ul>
            </div>
          )}

          {summaries.length > 0 && (
            <div className="flex flex-col gap-1">
              <div className="flex items-center gap-1.5 font-medium text-muted">
                <FileCode2 size={12} aria-hidden />
                <span>口径、公式与代码摘要</span>
              </div>
              <ul className="flex flex-col gap-1">
                {summaries.map((item, idx) => {
                  const isDigest = item.includes('SHA-256')
                  return (
                    <li
                      key={`${String(idx)}-${item}`}
                      className={`rounded-sm bg-surface-secondary px-2 py-1 text-foreground ${
                        isDigest ? 'font-mono break-all' : 'wrap-anywhere'
                      }`}
                    >
                      {item}
                    </li>
                  )
                })}
              </ul>
            </div>
          )}

          {ruleEntries.length > 0 && (
            <div className="flex flex-col gap-1" data-testid="node-evidence-rule-versions">
              <span className="font-medium text-muted">标准化规则版本</span>
              <div className="flex flex-wrap gap-1.5">
                {ruleEntries.map(([ruleId, vers]) => {
                  const hasUnlocked = vers.some((v) => v == null)
                  const versionLabel = vers.map((v) => (v == null ? '未锁定' : `v${formatNumber(v)}`)).join(' / ')
                  return (
                    <Chip
                      key={ruleId}
                      size="sm"
                      variant="soft"
                      color={hasUnlocked ? 'warning' : 'accent'}
                      className="font-mono text-[11px] tabular-nums"
                    >
                      <Chip.Label>
                        规则 {ruleId.slice(0, 8)} · {versionLabel}
                      </Chip.Label>
                    </Chip>
                  )
                })}
              </div>
            </div>
          )}

          <p className="font-mono text-[11px] break-all text-muted">
            节点 {evidence.node_id}（{evidence.node_type}） · 运行标识 {evidence.run_id}
            {evidence.canvas_version != null ? ` · 画布 v${formatNumber(evidence.canvas_version)}` : ''}
            {evidence.plan_digest ? ` · 摘要 ${evidence.plan_digest.slice(0, 12)}…` : ''}
          </p>
        </Card.Content>
      </Card>
    </section>
  )
}
