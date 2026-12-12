import { Button } from '@heroui/react'
import { useState } from 'react'
import type { NodeResult, Scalar } from '@/api/generated/model'
import { Chart } from '@/components/charts/Chart'
import { PivotTable } from '@/components/charts/PivotTable'
import { formatNumber } from '@/lib/format'
import { labels, modes, protection, type Display, type Step } from './model'

function cell(v: Scalar | null | undefined) {
  return typeof v === 'number'
    ? formatNumber(v, { maximumFractionDigits: 6 })
    : typeof v === 'boolean'
      ? v
        ? '是'
        : '否'
      : (v ?? '—')
}
function Preview({ result, display, personal }: { result: NodeResult; display: Display; personal: boolean }) {
  const columns = Object.keys(result.columns)
  const [page, setPage] = useState(0)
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
  if (!result.rows.length) return <p className="py-6 text-center text-muted">当前条件下没有数据</p>
  const values = columns.filter((c) => !result.dimensions.includes(c))
  if (display !== 'table' && !values.length) return <p>请先添加汇总度量，或切换到表格查看。</p>
  if (display === 'pivot') return <PivotTable result={result} />
  if (display === 'chart')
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
  return (
    <>
      <div className="max-h-60 overflow-auto">
        <table className="w-full text-left text-[13px] whitespace-nowrap tabular-nums">
          <thead className="sticky top-0 bg-surface-secondary">
            <tr>
              {columns.map((k) => (
                <th key={k} className="px-3 py-2 font-semibold">
                  {k}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {result.rows.slice(page * 50, page * 50 + 50).map((r, i) => (
              <tr key={i}>
                {columns.map((k) => (
                  <td className="border-b border-separator px-3 py-2" key={k}>
                    {cell(r[k])}
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {result.rows.length > 50 && (
        <div className="flex items-center justify-end gap-2 py-1">
          <Button
            size="sm"
            variant="outline"
            isDisabled={!page}
            onPress={() => {
              setPage(page - 1)
            }}
          >
            上一页
          </Button>
          {formatNumber(page + 1)} / {formatNumber(Math.ceil(result.rows.length / 50))}
          <Button
            size="sm"
            variant="outline"
            isDisabled={(page + 1) * 50 >= result.rows.length}
            onPress={() => {
              setPage(page + 1)
            }}
          >
            下一页
          </Button>
        </div>
      )}
    </>
  )
}
export function ResultPanel({
  node,
  result,
  personal,
  run,
  disabled,
}: {
  node?: Step
  result?: NodeResult
  personal: boolean
  run: () => void
  disabled: boolean
}) {
  const [display, setDisplay] = useState<Display>(node && 'display' in node ? (node.display ?? 'table') : 'table')
  return (
    <section
      aria-label="节点结果"
      className="min-w-0 rounded-lg border border-separator bg-surface p-3 text-sm shadow-surface"
    >
      <div className="mb-3 flex flex-wrap items-center gap-2">
        <h2 className="mr-auto font-semibold">{node ? labels[node.type] + ' · ' : ''}节点结果</h2>
        {(node?.type === 'aggregate' || node?.type === 'output') && !personal && (
          <div className="flex flex-wrap gap-1">
            {(['table', 'chart', 'pivot'] as const).map((mode) => (
              <Button
                key={mode}
                size="sm"
                variant={display === mode ? 'secondary' : 'ghost'}
                aria-pressed={display === mode}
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
      {result ? (
        <Preview result={result} display={display} personal={personal} />
      ) : (
        <p className="py-5 text-center text-muted">
          {node ? '保存画布后，预览所选节点的结果。' : '选择一个节点查看列结构和运行结果。'}
        </p>
      )}
    </section>
  )
}
