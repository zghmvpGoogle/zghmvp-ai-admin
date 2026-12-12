import { Button } from '@heroui/react'
import { useState } from 'react'
import type { NodeResult, Scalar } from '@/api/generated/model'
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

type PreviewProps = { result: NodeResult; display: Display; personal: boolean; grouped: boolean }
function Preview({ result, display, personal, grouped }: PreviewProps) {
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
  if (display === 'pivot') return <PivotTable result={result} grouped={grouped} />
  if (display === 'table') return <ResultTable result={result} />
  const values = columns.filter((c) => !result.dimensions.includes(c))
  if (!values.length) return <p>请先添加汇总度量，或切换到表格查看。</p>
  return (
    <Chart
      height={230}
      ariaLabel="汇总柱状图"
      option={{
        tooltip: { trigger: 'axis', renderMode: 'richText' },
        legend: { type: 'scroll' },
        grid: { left: 48, right: 24, bottom: 32 },
        xAxis: {
          type: 'category',
          data: result.rows.map(
            (r, i) => result.dimensions.map((d) => cell(r[d])).join(' · ') || `汇总 ${formatNumber(i + 1)}`,
          ),
        },
        yAxis: { type: 'value' },
        series: values.map((name) => ({
          type: 'bar',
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
}: {
  node?: Step
  label?: string
  result?: NodeResult
  personal: boolean
  grouped: boolean
  run: () => void
  disabled: boolean
}) {
  const [requested, setDisplay] = useState<Display>(
    node && 'display' in node.config ? (node.config.display ?? 'table') : 'table',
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
      {personal && <p className="mb-2 text-muted">涉人数据汇总前仅显示列名和类型。</p>}
      {issue && !result?.suppressed && (result?.schema_only || !!result?.rows.length) && (
        <p role="status" className="mb-2 text-muted">
          {issue}
        </p>
      )}
      {result ? (
        <Preview result={result} display={display} personal={personal} grouped={grouped} />
      ) : (
        <p className="py-5 text-center text-muted">
          {node ? '保存画布后，预览所选节点的结果。' : '选择一个节点查看列结构和运行结果。'}
        </p>
      )}
    </section>
  )
}
