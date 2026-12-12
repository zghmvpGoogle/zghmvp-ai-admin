import { useEffect, useRef, useState } from 'react'
import type { NodeResult, Scalar } from '@/api/generated/model'
import { observeDocumentThemeChange, readChartThemeTokens } from './chart-theme'
import { formatNumber } from '@/lib/format'

function pivotValue(value: Scalar | null | undefined) {
  return typeof value === 'boolean' ? (value ? '是' : '否') : (value ?? '—')
}

export const pivotNeedsGrouping = '透视表仅支持汇总结果，请先添加分组汇总。'

export function pivotIssue(result: NodeResult, grouped: boolean) {
  if (result.suppressed) return '受保护的结果无法显示透视表。'
  if (!grouped) return pivotNeedsGrouping
  if (result.schema_only || !result.rows.length) return '有汇总数据后才能查看透视表。'
  if (!Object.keys(result.columns).some((k) => !result.dimensions.includes(k))) return '请先添加汇总度量。'

  // S2 按行、列维度路径写入，不合并重复单元格。用与渲染一致的值检查所有行，包括无维度的总计。
  const paths = new Set<string>()
  for (const row of result.rows) {
    const path = JSON.stringify(result.dimensions.map((k) => String(pivotValue(row[k]))))
    if (paths.has(path)) return '多行数据对应同一透视单元格，请保留完整的分组维度或调整分组汇总。'
    paths.add(path)
  }
}

export function PivotTable({ result, grouped }: { result: NodeResult; grouped: boolean }) {
  const issue = pivotIssue(result, grouped)
  return issue ? <p role="status">{issue}</p> : <PivotView result={result} />
}

function PivotView({ result }: { result: NodeResult }) {
  const host = useRef<HTMLDivElement>(null)
  const [failed, setFailed] = useState(false)
  useEffect(() => {
    let disposed = false,
      cleanup: (() => void) | undefined
    void import('@antv/s2')
      .then(async ({ PivotSheet }) => {
        const el = host.current
        if (!el || disposed) return
        const [first, ...columns] = result.dimensions
        const values = Object.keys(result.columns).filter((k) => !result.dimensions.includes(k))
        const sheet = new PivotSheet(
          el,
          {
            fields: { rows: first ? [first] : [], columns, values },
            data: result.rows.map((row) => Object.fromEntries(Object.entries(row).map(([k, v]) => [k, pivotValue(v)]))),
            meta: values.map((field) => ({
              field,
              formatter: (v: unknown) =>
                typeof v === 'number' ? formatNumber(v, { maximumFractionDigits: 6 }) : typeof v === 'string' ? v : '—',
            })),
          },
          {
            width: el.clientWidth,
            height: el.clientHeight,
            showDefaultHeaderActionIcon: false,
            tooltip: { enable: false },
          },
        )
        const refresh = async () => {
          const t = readChartThemeTokens()
          const cell = (backgroundColor: string) => ({
            cell: {
              backgroundColor,
              crossBackgroundColor: backgroundColor,
              horizontalBorderColor: t.separator,
              verticalBorderColor: t.separator,
            },
            text: { fill: t.foreground },
            bolderText: { fill: t.foreground },
            measureText: { fill: t.foreground },
          })
          const header = cell(t.surfaceSecondary)
          sheet.setThemeCfg({
            theme: {
              background: { color: t.surface },
              cornerCell: header,
              colCell: header,
              rowCell: header,
              dataCell: cell(t.surface),
            },
          })
          sheet.changeSheetSize(el.clientWidth, el.clientHeight)
          await sheet.render()
        }
        const render = () => {
          void refresh().catch(() => {
            if (!disposed) setFailed(true)
          })
        }
        const observer = new ResizeObserver(render)
        const stop = observeDocumentThemeChange(render)
        cleanup = () => {
          observer.disconnect()
          stop()
          sheet.destroy()
        }
        observer.observe(el)
        await refresh()
      })
      .catch(() => {
        if (!disposed) setFailed(true)
      })
    return () => {
      disposed = true
      cleanup?.()
    }
  }, [result])
  return failed ? (
    <p role="alert">透视表加载失败，请切换表格查看</p>
  ) : (
    <div aria-label="透视表结果" className="h-60 min-w-0 overflow-hidden" ref={host} />
  )
}
