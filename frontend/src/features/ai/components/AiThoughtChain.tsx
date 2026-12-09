import { Button, Disclosure } from '@heroui/react'
import { useState } from 'react'

import { renderAssessmentToolOutputCard } from '@/features/ai/components/AiAssessmentToolCards'
import { AI_TOOL_TITLES } from '@/features/ai/constants'
import { EMPTY_DISPLAY, formatNumber } from '@/lib/format'

export type ThoughtStepStatus = 'running' | 'completed' | 'error' | 'denied'

export interface ThoughtStepItem {
  readonly toolCallId: string
  readonly toolName: string
  readonly status: ThoughtStepStatus
  readonly elapsedMs: number | null
  readonly output?: unknown
  readonly errorText?: string
}

export interface AiThoughtChainProps {
  readonly steps: readonly ThoughtStepItem[]
}

const FIELD_LABEL_MAP: Readonly<Record<string, string>> = {
  employee_no: '工号',
  display_name: '姓名',
  position: '岗位',
  member_status: '状态',
  primary_department: '主部门',
  roles: '角色',
  title: '标题',
  summary: '摘要',
  version: '版本',
  status: '状态',
  total: '总数',
  ok: '结果',
  updated_at: '更新时间',
}

function formatDurationMs(elapsedMs: number | null): string {
  if (elapsedMs === null || elapsedMs < 0) {
    return ''
  }
  if (elapsedMs < 1000) {
    return `${formatNumber(Math.round(elapsedMs))} ms`
  }
  return `${formatNumber(elapsedMs / 1000, { minimumFractionDigits: 1, maximumFractionDigits: 1 })} s`
}

function formatCompactCellValue(key: string, value: unknown): string {
  if (value === null || value === undefined || value === '') {
    return EMPTY_DISPLAY
  }
  if (typeof value === 'boolean') {
    return value ? '是' : '否'
  }
  if (typeof value === 'number') {
    return formatNumber(value)
  }
  if (typeof value === 'string') {
    if (key === 'member_status') {
      return value === 'active' ? '正常' : value === 'disabled' ? '已停用' : value
    }
    if (key === 'status' && value === 'draft') {
      return '草稿'
    }
    return value.length > 60 ? `${value.slice(0, 60)}…` : value
  }
  if (Array.isArray(value)) {
    const names = value
      .map((item) => {
        if (typeof item === 'string') return item
        if (typeof item === 'object' && item !== null) {
          const itemName = (item as Record<string, unknown>).name
          if (typeof itemName === 'string') {
            return itemName
          }
        }
        return ''
      })
      .filter(Boolean)
    return names.length > 0 ? names.join('、') : EMPTY_DISPLAY
  }
  if (typeof value === 'object' && 'name' in value && typeof (value as { name?: unknown }).name === 'string') {
    return (value as { name: string }).name
  }
  return EMPTY_DISPLAY
}

function renderToolOutputSummary(toolName: string, output: unknown) {
  if (output === null || output === undefined) {
    return <p className="text-xs text-muted">暂无返回结果</p>
  }
  const assessmentCard = renderAssessmentToolOutputCard(toolName, output)
  if (assessmentCard !== null) {
    return assessmentCard
  }
  if (typeof output === 'string') {
    return <p className="text-xs break-words text-foreground">{output}</p>
  }
  if (typeof output === 'number' || typeof output === 'boolean') {
    return <p className="text-xs text-foreground">{String(output)}</p>
  }
  if (typeof output !== 'object') {
    return <p className="text-xs text-muted">{EMPTY_DISPLAY}</p>
  }

  const record = output as Record<string, unknown>
  // 列表类只读结果（如 employee_search / announcement_list_drafts）用精简表格呈现
  if (Array.isArray(record.items)) {
    const rows = record.items.filter(
      (item): item is Record<string, unknown> => typeof item === 'object' && item !== null,
    )
    const total = typeof record.total === 'number' ? record.total : rows.length
    if (rows.length === 0) {
      return <p className="text-xs text-muted">未查询到符合条件的记录（共 0 条）</p>
    }
    const candidateKeys = ['employee_no', 'display_name', 'primary_department', 'member_status', 'title', 'version']
    const firstRow = rows[0] ?? {}
    const columns = candidateKeys.filter((k) => k in firstRow).slice(0, 4)

    return (
      <div className="flex flex-col gap-1.5">
        <p className="text-xs text-muted tabular-nums">
          共 {formatNumber(total)} 条（展示前 {formatNumber(Math.min(rows.length, 5))} 条）
        </p>
        {columns.length > 0 ? (
          <div className="overflow-x-auto rounded-sm border border-separator">
            <table className="w-full border-collapse text-left text-xs">
              <thead>
                <tr className="border-b border-separator bg-surface-secondary">
                  {columns.map((col) => (
                    <th key={col} className="px-2 py-1 font-medium whitespace-nowrap text-muted">
                      {FIELD_LABEL_MAP[col] ?? col}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody className="divide-y divide-separator bg-surface">
                {rows.slice(0, 5).map((row, idx) => (
                  <tr key={idx}>
                    {columns.map((col) => (
                      <td key={col} className="px-2 py-1 whitespace-nowrap text-foreground">
                        {formatCompactCellValue(col, row[col])}
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : null}
      </div>
    )
  }

  // 单对象只读结果用精简双列键值呈现
  const visibleEntries = Object.entries(record).filter(
    ([key]) => key !== 'employee_id' && key !== 'announcement_id' && key !== 'content_markdown',
  )
  if (visibleEntries.length === 0) {
    return <p className="text-xs text-muted">工具调用已完成</p>
  }
  return (
    <dl className="grid grid-cols-2 gap-x-3 gap-y-1.5 text-xs">
      {visibleEntries.slice(0, 8).map(([key, val]) => (
        <div key={key} className="min-w-0">
          <dt className="text-muted">{FIELD_LABEL_MAP[key] ?? key}</dt>
          <dd className="truncate font-medium text-foreground">{formatCompactCellValue(key, val)}</dd>
        </div>
      ))}
    </dl>
  )
}

function getStatusMeta(status: ThoughtStepStatus): { dotClass: string; label: string } {
  switch (status) {
    case 'running':
      return { dotClass: 'bg-accent animate-pulse motion-reduce:animate-none', label: '执行中' }
    case 'completed':
      return { dotClass: 'bg-success', label: '已完成' }
    case 'denied':
      return { dotClass: 'bg-warning', label: '已拒绝' }
    case 'error':
      return { dotClass: 'bg-danger', label: '执行失败' }
  }
}

/**
 * Ant Design X 风格可折叠 ThoughtChain（基于 HeroUI v3 Disclosure）：
 * 展示只读工具调用中文名、6px 状态圆点（运行中/已完成/失败）、耗时与精简表格/键值结果。
 */
export function AiThoughtChain({ steps }: AiThoughtChainProps) {
  const [expanded, setExpanded] = useState(false)

  if (steps.length === 0) {
    return null
  }

  const runningCount = steps.filter((s) => s.status === 'running').length
  const errorCount = steps.filter((s) => s.status === 'error' || s.status === 'denied').length
  const summaryDotClass =
    runningCount > 0
      ? 'bg-accent animate-pulse motion-reduce:animate-none'
      : errorCount > 0
        ? 'bg-danger'
        : 'bg-success'
  const summaryText =
    runningCount > 0
      ? `正在执行工具（${formatNumber(steps.length)} 步）`
      : `已完成 ${formatNumber(steps.length)} 项工具调用`

  return (
    <div data-testid="ai-thought-chain" className="rounded-lg border border-separator bg-surface-secondary">
      <Disclosure isExpanded={expanded} onExpandedChange={setExpanded}>
        <Disclosure.Heading>
          <Button
            slot="trigger"
            size="sm"
            variant="ghost"
            className="flex h-8 w-full items-center justify-between gap-2 rounded-md px-2.5 text-xs font-medium text-foreground"
          >
            <span className="flex min-w-0 items-center gap-2">
              <span aria-hidden="true" className={`size-1.5 shrink-0 rounded-full ${summaryDotClass}`} />
              <span className="truncate">{summaryText}</span>
            </span>
            <Disclosure.Indicator className="size-3.5 shrink-0 text-muted" />
          </Button>
        </Disclosure.Heading>
        <Disclosure.Content>
          <Disclosure.Body className="flex flex-col gap-2 border-t border-separator px-2.5 py-2">
            {steps.map((step) => {
              const title = AI_TOOL_TITLES[step.toolName] ?? step.toolName
              const meta = getStatusMeta(step.status)
              const durationText = formatDurationMs(step.elapsedMs)
              return (
                <div
                  key={step.toolCallId}
                  data-testid={`ai-thought-step-${step.toolName}`}
                  className="flex flex-col gap-1.5 rounded-md border border-separator bg-surface p-2"
                >
                  <div className="flex items-center justify-between gap-2 text-xs">
                    <span className="flex min-w-0 items-center gap-1.5 font-medium text-foreground">
                      <span aria-hidden="true" className={`size-1.5 shrink-0 rounded-full ${meta.dotClass}`} />
                      <span className="truncate">{title}</span>
                    </span>
                    <span className="flex shrink-0 items-center gap-2 text-muted tabular-nums">
                      <span>{meta.label}</span>
                      {durationText ? <span>{durationText}</span> : null}
                    </span>
                  </div>
                  {step.status === 'error' || step.status === 'denied' ? (
                    <p className="text-xs text-danger">{step.errorText || '工具执行未通过或已拒绝'}</p>
                  ) : step.status === 'completed' ? (
                    renderToolOutputSummary(step.toolName, step.output)
                  ) : (
                    <p className="text-xs text-muted">正在安全查询受限数据…</p>
                  )}
                </div>
              )
            })}
          </Disclosure.Body>
        </Disclosure.Content>
      </Disclosure>
    </div>
  )
}
