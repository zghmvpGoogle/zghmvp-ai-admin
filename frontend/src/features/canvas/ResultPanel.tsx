import { Button } from '@heroui/react'
import { useState } from 'react'
import type { ChartConfig, NodeResult, Scalar } from '@/api/generated/model'
import { Chart } from '@/components/charts/Chart'
import { PivotTable, pivotIssue } from '@/components/charts/PivotTable'
import { ProTable } from '@/components/common/ProTable'
import { formatNumber } from '@/lib/format'
import { modes, protection, type Display, type Step } from './model'

function cell(v: Scalar | null | undefined) {
  return typeof v === 'number'
    ? formatNumber(v, { maximumFractionDigits: 6 })
    : typeof v === 'boolean'
      ? v
        ? '是'
        : '否'
      : (v ?? '—')
}
function ResultTable({ result }: { result: NodeResult }) {
  const [{ page, page_size }, setPage] = useState({ page: 1, page_size: 50 })
  const start = (page - 1) * page_size
  const rows = result.rows.slice(start, start + page_size).map((row, i) => ({ row, id: String(start + i) }))
  return (
    <ProTable<(typeof rows)[number]>
      title="结果表格"
      ariaLabel="结果表格"
      defaultDensity="compact"
      maxBodyHeightClassName="max-h-60"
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
        result.rows.length > 50
          ? { page, pageSize: page_size, total: result.rows.length, onChange: setPage }
          : undefined
      }
    />
  )
}

type PreviewProps = { result: NodeResult; display: Display; personal: boolean; grouped: boolean; chart?: ChartConfig }
function Preview({ result, display, personal, grouped, chart }: PreviewProps) {
  const columns = Object.keys(result.columns)
  if (result.suppressed)
    return (
      <div role="status" className="rounded-md bg-warning-soft p-4 text-warning-soft-foreground">
        <strong className="mr-3">—</strong>
        {protection(result)}。为防止反推，相关分组和总计一并隐藏。
      </div>
    )
  if (result.schema_only || personal)
    return (
      <div className="flex flex-wrap gap-2">
        {columns.map((k) => (
          <span key={k} className="rounded-sm bg-surface-secondary px-2 py-1 font-mono break-all">
            {k} · {result.columns[k]}
          </span>
        ))}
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
}: {
  node?: Step
  label?: string
  result?: NodeResult
  personal: boolean
  grouped: boolean
  run: () => void
  disabled: boolean
  candidate?: boolean
  hint?: string
}) {
  const chart = node?.type === 'chart' ? node.config : undefined
  const [requested, setDisplay] = useState<Display>(
    chart ? 'chart' : node && 'display' in node.config ? (node.config.display ?? 'table') : 'table',
  )
  const switchable = (node?.type === 'aggregate' || node?.type === 'output') && !personal
  const issue = switchable && result ? pivotIssue(result, grouped) : undefined
  const display = requested === 'pivot' && (!result || issue) ? 'table' : requested
  return (
    <section
      aria-label="节点结果"
      className="min-w-0 rounded-lg border border-separator bg-surface p-3 text-sm shadow-surface"
    >
      <div className="mb-3 flex flex-wrap items-center gap-2">
        <h2 className="mr-auto font-semibold">{label ? label + ' · ' : ''}节点结果</h2>
        {chart &&
          chart.chart_type !== 'table' &&
          grouped &&
          !personal &&
          result &&
          !result.schema_only &&
          !result.suppressed &&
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
        {candidate && (
          <span role="status" className="rounded-sm bg-accent-soft px-2 py-1 text-xs text-accent-soft-foreground">
            候选预览 · 尚未正式保存
          </span>
        )}
        {switchable && (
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
        {node && (
          <Button size="sm" variant="outline" isDisabled={disabled} onPress={run}>
            预览节点
          </Button>
        )}
      </div>
      {hint && (
        <p role="status" className="mb-2 text-muted">
          {hint}
        </p>
      )}
      {personal && <p className="mb-2 text-muted">涉人数据汇总前仅显示列名和类型。</p>}
      {issue && !result?.suppressed && (result?.schema_only || !!result?.rows.length) && (
        <p role="status" className="mb-2 text-muted">
          {issue}
        </p>
      )}
      {result ? (
        <Preview result={result} display={display} personal={personal} grouped={grouped} chart={chart} />
      ) : (
        <p className="py-5 text-center text-muted">
          {node ? '结构待确定，请检查节点配置和上游连线。' : '选择一个节点查看列结构和运行结果。'}
        </p>
      )}
    </section>
  )
}
