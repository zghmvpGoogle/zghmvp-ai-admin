import { Button, Tabs } from '@heroui/react'
import { Crosshair } from 'lucide-react'
import { useEffect, useRef, useState } from 'react'
import type { ChartConfig, NodeResult, NodeStatus, Scalar } from '@/api/generated/model'
import { Chart, type ChartProps } from '@/components/charts/Chart'
import { PivotTable, pivotIssue } from '@/components/charts/PivotTable'
import { ProTable } from '@/components/common/ProTable'
import { formatNumber } from '@/lib/format'
import { modes, protection, rowSummary, type Display, type PortResult, type Step } from './model'
import { extractNodeEvidence, NodeEvidencePanel, type PortResultWithEvidence } from './NodeEvidencePanel'
import { stateLabels } from './run'
import { formatDataType } from './schema'

export type ResultView = '数据' | '结构' | '质量' | '日志'

export const RESULT_VIEWS: readonly ResultView[] = ['数据', '结构', '质量', '日志']

function cell(v: Scalar | null | undefined) {
  return typeof v === 'number'
    ? formatNumber(v, { maximumFractionDigits: 6 })
    : typeof v === 'boolean'
      ? v
        ? '是'
        : '否'
      : (v ?? '—')
}

function ResponsiveChart({
  option,
  ariaLabel,
  minHeight = 200,
}: {
  option: ChartProps['option']
  ariaLabel: string
  minHeight?: number
}) {
  const hostRef = useRef<HTMLDivElement>(null)
  const [height, setHeight] = useState(240)

  useEffect(() => {
    const el = hostRef.current
    if (!el || typeof ResizeObserver === 'undefined') return
    const observer = new ResizeObserver(([entry]) => {
      const next = Math.floor(entry?.contentRect.height ?? 0)
      if (next >= minHeight) setHeight(next)
    })
    observer.observe(el)
    return () => {
      observer.disconnect()
    }
  }, [minHeight])

  return (
    <div ref={hostRef} className="min-h-[200px] w-full flex-1">
      <Chart height={height} ariaLabel={ariaLabel} option={option} />
    </div>
  )
}

export function ResultTable({ result }: { result: PortResult }) {
  const [{ page, page_size }, setPage] = useState({ page: 1, page_size: 50 })
  const totalPages = Math.max(1, Math.ceil(result.rows.length / page_size))
  const safePage = Math.max(1, Math.min(page, totalPages))
  if (page !== safePage) {
    setPage({ page: safePage, page_size })
  }
  const start = (safePage - 1) * page_size
  const rows = result.rows.slice(start, start + page_size).map((row, i) => ({ row, id: String(start + i) }))
  return (
    <ProTable<(typeof rows)[number]>
      chrome="embedded"
      title="结果表格"
      ariaLabel="结果表格"
      defaultDensity="compact"
      totalLabel={(total) => `已返回 ${formatNumber(total)} 行`}
      minTableWidthClassName="min-w-full"
      columns={Object.keys(result.columns).map((key) => ({
        id: `field-${key}`,
        header: key,
        cell: ({ row }) => cell(row[key]),
        cellClassName: 'tabular-nums',
      }))}
      data={rows}
      getRowId={({ id }) => id}
      total={result.rows.length}
      pagination={
        result.rows.length > page_size || safePage > 1
          ? { page: safePage, pageSize: page_size, total: result.rows.length, onChange: setPage }
          : undefined
      }
    />
  )
}

type PreviewProps = { result: NodeResult; display: Display; personal: boolean; grouped: boolean; chart?: ChartConfig }
function Preview({ result, display, personal, grouped, chart }: PreviewProps) {
  const columns = Object.keys(result.columns)
  if (result.suppressed || result.protected_display)
    return (
      <div role="status" className="m-3 rounded-md bg-warning-soft p-3 text-warning-soft-foreground">
        <strong className="mr-3">—</strong>
        {protection(result)}。为防止反推，相关分组和总计一并隐藏。
      </div>
    )
  if (result.schema_only || personal)
    return (
      <div className="flex flex-wrap gap-1.5 p-3">
        {columns.map((k) => {
          const rawType = result.columns[k]
          const typeLabel = formatDataType(rawType) || rawType
          return (
            <span
              key={k}
              title={rawType ? `${k}（${rawType}）` : k}
              className="rounded-sm border border-separator/70 bg-surface-secondary px-2 py-0.5 font-mono text-xs break-all"
            >
              {k} · {typeLabel}
            </span>
          )
        })}
      </div>
    )
  if (!result.rows.length)
    return (
      <p role="status" className="py-6 text-center text-muted">
        无数据
      </p>
    )
  if (chart && !grouped)
    return (
      <p role="status" className="p-3">
        图表只能展示汇总结果。
      </p>
    )
  if (display === 'pivot')
    return (
      <div className="min-h-0 flex-1 overflow-auto p-2">
        <PivotTable result={result} grouped={grouped} />
      </div>
    )
  if (display === 'table' && chart?.chart_type !== 'table') return <ResultTable result={result} />
  const values = chart?.measures ?? columns.filter((c) => !result.dimensions.includes(c))
  if (!values.length) return <p className="p-3">请先添加汇总度量，或切换到表格查看。</p>
  const axis = chart?.axis
  const dims = axis ? [axis, ...result.dimensions.filter((d) => d !== axis)] : result.dimensions
  const type = chart?.chart_type ?? 'bar'
  if (type === 'table') {
    const selected = Object.fromEntries(
      [...dims, ...values].map((k) => {
        const column = result.columns[k]
        if (!column) throw new Error('汇总结果缺少已配置的列')
        return [k, column] as const
      }),
    )
    return <ResultTable result={{ ...result, columns: selected }} />
  }
  const labels = result.rows.map((r, i) => dims.map((d) => cell(r[d])).join(' · ') || `汇总 ${formatNumber(i + 1)}`)
  const legend = { type: 'scroll', top: 0, selectedMode: false } as const
  const ariaLabel = `汇总${type === 'pie' ? '饼' : type === 'line' ? '折线' : '柱状'}图 · ${values.join('、')}`
  // ECharts 绘制时会重写容器的无障碍名称，显式沿用加载前的名称。
  const aria = { enabled: true, label: { description: ariaLabel } }
  if (type === 'pie') {
    const [name] = values
    if (!name || values.length !== 1) throw new Error('饼图只能展示一个度量')
    const data = labels.map((label, i) => ({ name: label, value: result.rows[i]?.[name] }))
    if (data.some((d) => typeof d.value !== 'number' || d.value < 0) || !data.some((d) => d.value))
      return (
        <p role="status" className="p-3">
          饼图需要非负数值且至少有一项大于零，请查看数据表。
        </p>
      )
    return (
      <div className="flex min-h-0 flex-1 p-2">
        <ResponsiveChart
          ariaLabel={ariaLabel}
          option={{
            aria,
            tooltip: { trigger: 'item', renderMode: 'richText' },
            legend: { ...legend, data: labels },
            series: [
              {
                type,
                name,
                radius: '62%',
                center: ['50%', '56%'],
                data: data.map((d) => ({ name: d.name, value: Number(d.value) })),
              },
            ],
          }}
        />
      </div>
    )
  }
  const cartesianType: 'bar' | 'line' = type === 'line' ? 'line' : 'bar'
  return (
    <div className="flex min-h-0 flex-1 p-2">
      <ResponsiveChart
        ariaLabel={ariaLabel}
        option={{
          aria,
          tooltip: { trigger: 'axis', renderMode: 'richText' },
          legend: { ...legend, data: values },
          grid: { top: 40, left: 48, right: 24, bottom: 32 },
          xAxis: { type: 'category', data: labels, axisLabel: { hideOverlap: true } },
          yAxis: { type: 'value' },
          series: values.map((name) => ({
            type: cartesianType,
            name,
            data: result.rows.map((r) => {
              const v = r[name]
              return typeof v === 'number' ? v : '-'
            }),
          })),
        }}
      />
    </div>
  )
}

function Quality({ result }: { result: PortResult }) {
  const total = result.rows.length
  return (
    <div className="grid gap-1.5 p-3 text-xs tabular-nums">
      <p className="text-muted">仅统计本次返回的可见行，空值不含空字符串。</p>
      <div className="grid gap-1">
        {Object.keys(result.columns).map((name) => {
          const missing = result.rows.reduce((sum, row) => sum + (row[name] == null ? 1 : 0), 0)
          const ratio = total > 0 ? Math.round((missing / total) * 100) : 0
          return (
            <div
              key={name}
              className="grid grid-cols-[minmax(0,1fr)_84px_auto] items-center gap-3 border-b border-separator/70 py-1.5"
            >
              <span className="truncate font-mono text-foreground" title={name}>
                {name}
              </span>
              <div className="h-1.5 overflow-hidden rounded-full bg-surface-secondary" aria-hidden>
                <div
                  className={`h-full rounded-full ${missing > 0 ? 'bg-warning' : 'bg-success'}`}
                  style={{ width: `${String(missing > 0 ? Math.max(8, ratio) : 100)}%` }}
                />
              </div>
              <span className="text-end text-muted">
                空值 {formatNumber(missing)} / {formatNumber(total)}
              </span>
            </div>
          )
        })}
      </div>
    </div>
  )
}

export function RunProgressList({
  progress,
  nodeNames,
  locateNode,
}: {
  progress: NodeStatus[]
  nodeNames?: ReadonlyMap<string, string>
  locateNode?: (nodeId: string) => void
}) {
  if (!progress.length) return null
  const maxMs = Math.max(1, ...progress.map((item) => item.duration_ms))
  return (
    <div className="mt-2 grid gap-1 border-t border-separator/70 pt-2">
      <p className="text-xs font-medium text-muted">本次运行节点耗时</p>
      {progress.map((item) => {
        const name = nodeNames?.get(item.node_id) ?? item.node_id
        const label = item.error_code === 'ANALYSIS_TIMEOUT' ? '超时' : stateLabels[item.state]
        const barWidth = Math.max(6, Math.round((item.duration_ms / maxMs) * 100))
        return (
          <div
            key={item.node_id}
            className="grid grid-cols-[minmax(0,1fr)_72px_92px_auto] items-center gap-2 rounded-sm px-1.5 py-1 text-xs tabular-nums hover:bg-surface-secondary/70"
          >
            <span className="truncate font-medium text-foreground" title={name}>
              {name}
            </span>
            <span
              className={
                item.state === 'failed'
                  ? 'font-medium text-danger'
                  : item.state === 'succeeded'
                    ? 'text-success'
                    : 'text-muted'
              }
            >
              {label}
            </span>
            <div className="flex items-center gap-1.5">
              <div className="h-1.5 flex-1 overflow-hidden rounded-full bg-surface-secondary" aria-hidden>
                <div
                  className={`h-full rounded-full ${item.state === 'failed' ? 'bg-danger' : 'bg-accent'}`}
                  style={{ width: `${String(barWidth)}%` }}
                />
              </div>
              <span className="shrink-0 text-muted">{formatNumber(item.duration_ms)}ms</span>
            </div>
            {locateNode ? (
              <Button
                size="sm"
                variant="ghost"
                className="h-6 gap-1 px-1.5 text-xs"
                aria-label={`回到计算步骤 · 定位${name}`}
                onPress={() => {
                  locateNode(item.node_id)
                }}
              >
                <Crosshair size={12} aria-hidden />
                <span className="hidden sm:inline">回到计算步骤</span>
              </Button>
            ) : (
              <span />
            )}
          </div>
        )
      })}
    </div>
  )
}

export function resolveDisplayControls({
  node,
  input,
  personal,
  grouped,
  result,
  requested,
}: {
  node?: Step
  input?: boolean
  personal: boolean
  grouped: boolean
  result?: PortResult
  requested: Display
}) {
  const chart = !input && node?.type === 'chart' ? node.config : undefined
  const switchable = !input && (node?.type === 'aggregate' || node?.type === 'output') && !personal
  const hidden = result?.suppressed || !!result?.protected_display
  const visible = result && !hidden && !personal && !result.schema_only && (!chart || grouped) ? result : undefined
  const issue = switchable && result && !hidden ? pivotIssue(result, grouped) : undefined
  const display: Display = requested === 'pivot' && (!result || issue) ? 'table' : requested
  const canToggleChartTable = Boolean(
    chart &&
    chart.chart_type !== 'table' &&
    grouped &&
    !personal &&
    result &&
    !result.schema_only &&
    !hidden &&
    result.rows.length,
  )
  return { chart, switchable, hidden, visible, issue, display, canToggleChartTable }
}

export function defaultDisplayForNode(node?: Step, input?: boolean): Display {
  if (!input && node?.type === 'chart') return 'chart'
  if (!input && node && 'display' in node.config) return node.config.display ?? 'table'
  return 'table'
}

export function ResultPanel({
  node,
  label,
  result,
  personal,
  grouped,
  run,
  disabled,
  candidate,
  hint,
  input,
  status,
  allProgress,
  nodeNames,
  locateNode,
  stale,
  waiting,
  failure,
  hideHeader = false,
  embeddedHeader = false,
  view: controlledView,
  onViewChange,
  display: controlledDisplay,
  onDisplayChange,
}: {
  node?: Step
  label?: string
  result?: PortResultWithEvidence
  input?: boolean
  status?: NodeStatus
  allProgress?: NodeStatus[]
  nodeNames?: ReadonlyMap<string, string>
  locateNode?: (nodeId: string) => void
  stale?: boolean
  waiting?: boolean
  failure?: 'failed' | 'cancelled'
  personal: boolean
  grouped: boolean
  run: () => void
  disabled: boolean
  candidate?: boolean
  hint?: string
  hideHeader?: boolean
  embeddedHeader?: boolean
  view?: ResultView
  onViewChange?: (next: ResultView) => void
  display?: Display
  onDisplayChange?: (next: Display) => void
}) {
  const [internalView, setInternalView] = useState<ResultView>('数据')
  const [internalDisplay, setInternalDisplay] = useState<Display>(() => defaultDisplayForNode(node, input))

  const view = controlledView ?? internalView
  const setView = onViewChange ?? setInternalView
  const requested = controlledDisplay ?? internalDisplay
  const setDisplay = onDisplayChange ?? setInternalDisplay

  const { chart, switchable, hidden, visible, issue, display, canToggleChartTable } = resolveDisplayControls({
    node,
    input,
    personal,
    grouped,
    result,
    requested,
  })

  const message = stale
    ? '结果已过期，配置或上游已更改，请重新运行。'
    : status?.state === 'failed' || failure === 'failed'
      ? status?.error_code === 'ANALYSIS_TIMEOUT'
        ? '运行超时，请缩小范围后重试。'
        : '运行失败，请检查节点配置后重试。'
      : failure === 'cancelled'
        ? '运行已取消。'
        : waiting
          ? '正在等待端口结果…'
          : undefined
  const state = status ? stateLabels[status.state] : undefined
  const nodeEvidence = extractNodeEvidence(result)

  const renderContent = () => {
    if (view === '数据') {
      const showSchemaNotice = Boolean(result?.schema_only && !personal && !hidden && !message)
      const showIssueNotice = Boolean(issue && !result?.suppressed && (result?.schema_only || result?.rows.length))
      return (
        <div className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden">
          {(hint || personal || showSchemaNotice || showIssueNotice) && (
            <div className="flex shrink-0 flex-wrap items-center gap-x-3 gap-y-1 border-b border-separator/60 bg-surface-secondary/40 px-3 py-1.5 text-xs text-muted">
              {hint && <span role="status">{hint}</span>}
              {personal && <span>涉人数据汇总前仅显示列名和类型。</span>}
              {showSchemaNotice && <span>当前仅有列结构，运行后可查看数据。</span>}
              {showIssueNotice && <span role="status">{issue}</span>}
            </div>
          )}
          {!message && !stale && nodeEvidence && (
            <NodeEvidencePanel evidence={nodeEvidence} displayedRows={result?.rows.length} compact />
          )}
          {message ? (
            <p role="status" className="m-auto px-3 py-4 text-center text-muted">
              {message}
            </p>
          ) : result ? (
            <Preview result={result} display={display} personal={personal} grouped={grouped} chart={chart} />
          ) : (
            <p className="m-auto px-3 py-5 text-center text-muted">
              {node ? '结构待确定，请检查节点配置和上游连线。' : '选择一个节点查看列结构和运行结果。'}
            </p>
          )}
        </div>
      )
    }

    if (view === '结构') {
      return (
        <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain">
          {hidden ? (
            <p className="p-3">— 当前结果已受保护。</p>
          ) : result ? (
            <Preview result={{ ...result, schema_only: true }} display="table" personal={personal} grouped={grouped} />
          ) : (
            <p className="p-3 text-muted">结构待确定，请检查节点配置和上游连线。</p>
          )}
        </div>
      )
    }

    if (view === '质量') {
      return (
        <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain">
          {message ? (
            <p className="p-3 text-muted">{message}</p>
          ) : visible?.rows.length ? (
            <Quality result={visible} />
          ) : (
            <p className="p-3 text-muted">
              {hidden || personal ? '受保护数据不提供质量统计。' : '暂无可统计的可见行。'}
            </p>
          )}
        </div>
      )
    }

    return (
      <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain p-3 text-sm tabular-nums">
        {/* 仅呈现已知状态与耗时，不输出异常原文、配置、标识或数据行。 */}
        <p>{message ?? state ?? (visible ? '已收到端口结果' : '暂无运行记录')}</p>
        {status && !stale && (
          <p className="mt-1 text-xs text-muted">
            节点状态 · {state} · 耗时 {formatNumber(status.duration_ms)} 毫秒
          </p>
        )}
        {allProgress && allProgress.length > 0 && !stale && (
          <RunProgressList progress={allProgress} nodeNames={nodeNames} locateNode={locateNode} />
        )}
        {!stale && nodeEvidence && <NodeEvidencePanel evidence={nodeEvidence} displayedRows={result?.rows.length} />}
      </div>
    )
  }

  if (embeddedHeader) {
    return <div className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden text-sm">{renderContent()}</div>
  }

  return (
    <Tabs
      className="flex min-h-0 min-w-0 flex-1 flex-col gap-0 text-sm"
      selectedKey={view}
      onSelectionChange={(id) => {
        setView(String(id) as ResultView)
      }}
    >
      <div className="flex min-w-0 shrink-0 flex-wrap items-center gap-x-2 gap-y-1 border-b border-separator px-3 py-1.5">
        <Tabs.ListContainer className="max-w-full">
          <Tabs.List aria-label="结果视图">
            {RESULT_VIEWS.map((tab) => (
              <Tabs.Tab key={tab} id={tab} className="text-xs">
                {tab}
                <Tabs.Indicator />
              </Tabs.Tab>
            ))}
          </Tabs.List>
        </Tabs.ListContainer>
        {!hideHeader && (
          <h2 className="me-auto min-w-0 text-xs font-semibold wrap-anywhere">
            {label ? label + ' · ' : ''}
            {input ? '输入来源' : '节点结果'}
          </h2>
        )}
        {hideHeader && <span className="me-auto" />}
        {!hideHeader && visible && !message && view !== '日志' && (visible.row_count != null || visible.truncated) && (
          <span className="text-xs text-muted tabular-nums">{rowSummary(visible)}</span>
        )}
        {view === '数据' && canToggleChartTable && (
          <Button
            size="sm"
            variant="secondary"
            onPress={() => {
              setDisplay(display === 'chart' ? 'table' : 'chart')
            }}
          >
            {display === 'chart' ? '查看数据表' : '返回图表'}
          </Button>
        )}
        {!hideHeader && candidate && (
          <span role="status" className="rounded-sm bg-accent-soft px-2 py-0.5 text-xs text-accent-soft-foreground">
            候选预览 · 尚未正式保存
          </span>
        )}
        {view === '数据' && switchable && (
          <div className="flex flex-wrap gap-1">
            {(['table', 'chart', 'pivot'] as const).map((mode) => (
              <Button
                key={mode}
                size="sm"
                variant={display === mode ? 'secondary' : 'ghost'}
                aria-pressed={display === mode}
                isDisabled={mode === 'pivot' && (!result || !!issue)}
                onPress={() => {
                  setDisplay(mode)
                }}
              >
                {modes[mode]}
              </Button>
            ))}
          </div>
        )}
        {!hideHeader && node && (
          <Button size="sm" variant="outline" isDisabled={disabled} onPress={run}>
            {input ? '预览上游端口' : '预览节点'}
          </Button>
        )}
      </div>
      <div className="flex min-h-0 flex-1 flex-col overflow-hidden">{renderContent()}</div>
    </Tabs>
  )
}
