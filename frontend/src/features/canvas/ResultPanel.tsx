import { Button, Tabs } from '@heroui/react'
import { useState } from 'react'
import type { ChartConfig, NodeResult, NodeStatus, Scalar } from '@/api/generated/model'
import { Chart } from '@/components/charts/Chart'
import { PivotTable, pivotIssue } from '@/components/charts/PivotTable'
import { ProTable } from '@/components/common/ProTable'
import { formatNumber } from '@/lib/format'
import { modes, protection, rowSummary, type Display, type Step, type PortResult } from './model'
import { stateLabels } from './run'
import { formatDataType } from './schema'

function cell(v: Scalar | null | undefined) {
  return typeof v === 'number'
    ? formatNumber(v, { maximumFractionDigits: 6 })
    : typeof v === 'boolean'
      ? v
        ? '是'
        : '否'
      : (v ?? '—')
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
      <div role="status" className="rounded-md bg-warning-soft p-4 text-warning-soft-foreground">
        <strong className="mr-3">—</strong>
        {protection(result)}。为防止反推，相关分组和总计一并隐藏。
      </div>
    )
  if (result.schema_only || personal)
    return (
      <div className="flex flex-wrap gap-2">
        {columns.map((k) => {
          const rawType = result.columns[k]
          const typeLabel = formatDataType(rawType) || rawType
          return (
            <span
              key={k}
              title={rawType ? `${k}（${rawType}）` : k}
              className="rounded-sm bg-surface-secondary px-2 py-1 font-mono break-all"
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
  if (chart && !grouped) return <p role="status">图表只能展示汇总结果。</p>
  if (display === 'pivot') return <PivotTable result={result} grouped={grouped} />
  if (display === 'table' && chart?.chart_type !== 'table') return <ResultTable result={result} />
  const values = chart?.measures ?? columns.filter((c) => !result.dimensions.includes(c))
  if (!values.length) return <p>请先添加汇总度量，或切换到表格查看。</p>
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
      return <p role="status">饼图需要非负数值且至少有一项大于零，请查看数据表。</p>
    return (
      <Chart
        height={250}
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
    )
  }
  return (
    <Chart
      height={230}
      ariaLabel={ariaLabel}
      option={{
        aria,
        tooltip: { trigger: 'axis', renderMode: 'richText' },
        legend: { ...legend, data: values },
        grid: { top: 44, left: 48, right: 24, bottom: 36 },
        xAxis: { type: 'category', data: labels, axisLabel: { hideOverlap: true } },
        yAxis: { type: 'value' },
        series: values.map((name) => ({
          type,
          name,
          data: result.rows.map((r) => {
            const v = r[name]
            return typeof v === 'number' ? v : '-'
          }),
        })),
      }}
    />
  )
}
function Quality({ result }: { result: PortResult }) {
  return (
    <div className="grid gap-2 text-sm tabular-nums">
      <p className="text-xs text-muted">仅统计本次返回的可见行，空值不含空字符串。</p>
      {Object.keys(result.columns).map((name) => {
        const missing = result.rows.reduce((sum, row) => sum + (row[name] == null ? 1 : 0), 0)
        return (
          <div key={name} className="flex flex-wrap justify-between gap-2 border-b border-separator py-1">
            <span className="font-mono break-all">{name}</span>
            <span>
              空值 {formatNumber(missing)} / {formatNumber(result.rows.length)}
            </span>
          </div>
        )
      })}
    </div>
  )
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
  waiting,
  stale,
  failure,
  hideHeader = false,
}: {
  node?: Step
  label?: string
  result?: PortResult
  input?: boolean
  status?: NodeStatus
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
}) {
  const [view, setView] = useState('数据')
  const chart = !input && node?.type === 'chart' ? node.config : undefined
  const [requested, setDisplay] = useState<Display>(
    chart ? 'chart' : !input && node && 'display' in node.config ? (node.config.display ?? 'table') : 'table',
  )
  const switchable = !input && (node?.type === 'aggregate' || node?.type === 'output') && !personal
  const hidden = result?.suppressed || !!result?.protected_display
  const visible = result && !hidden && !personal && !result.schema_only && (!chart || grouped) ? result : undefined
  const issue = switchable && result && !hidden ? pivotIssue(result, grouped) : undefined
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
  const display = requested === 'pivot' && (!result || issue) ? 'table' : requested
  return (
    <Tabs
      className="flex min-h-0 min-w-0 flex-1 flex-col gap-2 text-sm"
      selectedKey={view}
      onSelectionChange={(id) => {
        setView(String(id))
      }}
    >
      <div className="flex min-w-0 shrink-0 flex-wrap items-center gap-x-2 gap-y-1">
        <Tabs.ListContainer className="max-w-full">
          <Tabs.List aria-label="结果视图">
            {['数据', '结构', '质量', '日志'].map((tab) => (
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
        {view === '数据' &&
          chart &&
          chart.chart_type !== 'table' &&
          grouped &&
          !personal &&
          result &&
          !result.schema_only &&
          !hidden &&
          !!result.rows.length && (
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
          <span role="status" className="rounded-sm bg-accent-soft px-2 py-1 text-xs text-accent-soft-foreground">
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
      <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain">
        <Tabs.Panel id="数据" className="min-w-0">
          {hint && (
            <p role="status" className="mb-2 text-muted">
              {hint}
            </p>
          )}
          {personal && <p className="mb-2 text-muted">涉人数据汇总前仅显示列名和类型。</p>}
          {result?.schema_only && !personal && !hidden && !message && (
            <p className="mb-2 text-muted">当前仅有列结构，运行后可查看数据。</p>
          )}
          {issue && !result?.suppressed && (result?.schema_only || !!result?.rows.length) && (
            <p role="status" className="mb-2 text-muted">
              {issue}
            </p>
          )}
          {message ? (
            <p role="status" className="py-3 text-center text-muted">
              {message}
            </p>
          ) : result ? (
            <Preview result={result} display={display} personal={personal} grouped={grouped} chart={chart} />
          ) : (
            <p className="py-5 text-center text-muted">
              {node ? '结构待确定，请检查节点配置和上游连线。' : '选择一个节点查看列结构和运行结果。'}
            </p>
          )}
        </Tabs.Panel>
        <Tabs.Panel id="结构" className="min-w-0">
          {hidden ? (
            <p>— 当前结果已受保护。</p>
          ) : result ? (
            <Preview result={{ ...result, schema_only: true }} display="table" personal={personal} grouped={grouped} />
          ) : (
            <p>结构待确定，请检查节点配置和上游连线。</p>
          )}
        </Tabs.Panel>
        <Tabs.Panel id="质量" className="min-w-0">
          {message ??
            (visible?.rows.length ? (
              <Quality result={visible} />
            ) : hidden || personal ? (
              '受保护数据不提供质量统计。'
            ) : (
              '暂无可统计的可见行。'
            ))}
        </Tabs.Panel>
        <Tabs.Panel id="日志" className="min-w-0 text-sm tabular-nums">
          {/* 仅呈现已知状态与耗时，不输出异常原文、配置、标识或数据行。 */}
          <p>{message ?? state ?? (visible ? '已收到端口结果' : '暂无运行记录')}</p>
          {status && !stale && (
            <p>
              节点状态 · {state} · 耗时 {formatNumber(status.duration_ms)} 毫秒
            </p>
          )}
        </Tabs.Panel>
      </div>
    </Tabs>
  )
}
