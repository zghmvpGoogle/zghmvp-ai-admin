import { useEffect, useRef, useState } from 'react'
import type { NodeResult } from '@/api/generated/model'
import { observeDocumentThemeChange, readChartThemeTokens } from './chart-theme'
import { formatNumber } from '@/lib/format'

export function PivotTable({ result }: { result: NodeResult }) {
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
            data: result.rows.map((row) =>
              Object.fromEntries(
                Object.entries(row).map(([k, v]) => [k, typeof v === 'boolean' ? (v ? '是' : '否') : (v ?? '—')]),
              ),
            ),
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
