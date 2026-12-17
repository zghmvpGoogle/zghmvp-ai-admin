import { Button } from '@heroui/react'
import { useMemo, useState } from 'react'

import type { Scalar } from '@/api/generated/model'
import { ProTable, type ProTableColumn } from '@/components/common/ProTable'
import { EMPTY_DISPLAY, formatNumber } from '@/lib/format'

export interface DeliverableDataTableProps {
  title: string
  columns: Record<string, string>
  rows: readonly Record<string, Scalar | null>[]
  rowCount?: number
  truncated?: boolean
  linkageKeys?: readonly string[]
  activeLinkageFilters?: Readonly<Record<string, Scalar | Scalar[]>>
  onTriggerLinkage?: (filters: Record<string, Scalar>) => void
  pageSize?: number
}

interface IndexedRow {
  id: string
  data: Record<string, Scalar | null>
}

function formatCellValue(value: Scalar | null | undefined): string {
  if (value === null || value === undefined || value === '') {
    return EMPTY_DISPLAY
  }
  if (typeof value === 'number') {
    return formatNumber(value, { maximumFractionDigits: 6 })
  }
  if (typeof value === 'boolean') {
    return value ? '是' : '否'
  }
  return value
}

export function DeliverableDataTable({
  title,
  columns,
  rows,
  rowCount,
  truncated = false,
  linkageKeys = [],
  activeLinkageFilters,
  onTriggerLinkage,
  pageSize = 20,
}: DeliverableDataTableProps) {
  const [paginationState, setPaginationState] = useState({ page: 1, page_size: pageSize })

  const columnNames = useMemo(() => {
    const declared = Object.keys(columns)
    if (declared.length > 0) {
      return declared
    }
    return Object.keys(rows[0] ?? {})
  }, [columns, rows])

  const linkageSet = useMemo(() => new Set(linkageKeys), [linkageKeys])

  const totalPages = Math.max(1, Math.ceil(rows.length / paginationState.page_size))
  const safePage = Math.max(1, Math.min(paginationState.page, totalPages))
  if (safePage !== paginationState.page) {
    setPaginationState({ page: safePage, page_size: paginationState.page_size })
  }

  const start = (safePage - 1) * paginationState.page_size
  const pagedRows = useMemo<IndexedRow[]>(
    () =>
      rows.slice(start, start + paginationState.page_size).map((data, index) => ({
        id: String(start + index),
        data,
      })),
    [paginationState.page_size, rows, start],
  )

  const tableColumns = useMemo<ProTableColumn<IndexedRow>[]>(
    () =>
      columnNames.map((colName) => {
        const isLinkageCol = Boolean(onTriggerLinkage && linkageSet.has(colName))
        return {
          id: `col-${colName}`,
          header: isLinkageCol ? `${colName}（可联动）` : colName,
          cellClassName: 'tabular-nums whitespace-nowrap',
          cell: (item) => {
            const rawVal = item.data[colName]
            const formatted = formatCellValue(rawVal)
            if (isLinkageCol && rawVal !== null && rawVal !== undefined && rawVal !== '') {
              const activeVal = activeLinkageFilters?.[colName]
              const isSelected = Array.isArray(activeVal) ? activeVal.includes(rawVal) : activeVal === rawVal
              return (
                <Button
                  type="button"
                  size="sm"
                  variant={isSelected ? 'secondary' : 'ghost'}
                  aria-pressed={isSelected}
                  aria-label={`按 ${colName} 为 ${formatted} 联动筛选`}
                  className={`h-6 min-w-0 rounded-sm px-1.5 text-xs ${
                    isSelected ? 'bg-accent-soft text-accent-soft-foreground' : 'text-link'
                  }`}
                  onPress={() => {
                    onTriggerLinkage?.({ [colName]: rawVal })
                  }}
                >
                  {formatted}
                </Button>
              )
            }
            return formatted
          },
        }
      }),
    [activeLinkageFilters, columnNames, linkageSet, onTriggerLinkage],
  )

  const displayTotal = rowCount ?? rows.length

  return (
    <div className="min-w-0 overflow-hidden rounded-md border border-separator bg-surface">
      <ProTable<IndexedRow>
        chrome="embedded"
        title={title}
        ariaLabel={title}
        defaultDensity="compact"
        minTableWidthClassName="min-w-full"
        columns={tableColumns}
        data={pagedRows}
        getRowId={(item) => item.id}
        total={rows.length}
        totalLabel={() =>
          truncated
            ? `已展示 ${formatNumber(rows.length)} / ${formatNumber(displayTotal)} 行（已截断）`
            : `共 ${formatNumber(displayTotal)} 行`
        }
        emptyState={<span className="text-xs text-muted">暂无明细数据，调整筛选或联动条件后将在此展示</span>}
        pagination={
          rows.length > paginationState.page_size || safePage > 1
            ? {
                page: safePage,
                pageSize: paginationState.page_size,
                total: rows.length,
                onChange: setPaginationState,
              }
            : undefined
        }
      />
    </div>
  )
}
