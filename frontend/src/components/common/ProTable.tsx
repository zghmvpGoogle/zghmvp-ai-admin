import {
  Alert,
  Button,
  Card,
  Checkbox,
  Chip,
  Dropdown,
  Header,
  Label,
  Pagination,
  Popover,
  Spinner,
} from '@heroui/react'
import {
  columnVisibilityFeature,
  rowSelectionFeature,
  rowSortingFeature,
  tableFeatures,
  useTable,
  type ColumnDef,
  type ColumnVisibilityState,
  type RowData,
  type RowSelectionState,
  type SortingState,
} from '@tanstack/react-table'
import { useVirtualizer } from '@tanstack/react-virtual'
import { ArrowDown, ArrowUp, ArrowUpDown, Columns3, RefreshCw, Rows3 } from 'lucide-react'
import { type ReactNode, useId, useMemo, useRef, useState } from 'react'

import { ProSelect } from '@/components/common/ProSelect'
import { useTableScrollPing } from '@/components/common/useTableScrollPing'
import { EMPTY_DISPLAY, formatNumber } from '@/lib/format'

export type ProTableDensity = 'comfortable' | 'default' | 'compact'
export type ProTableColumnFixed = 'left' | 'right'

export type ProStatusTone = 'success' | 'warning' | 'danger' | 'accent' | 'muted'
export type ProChipColor = 'accent' | 'success' | 'warning' | 'danger' | 'default'

export interface ProRowActionItem {
  key: string
  label: string
  tone?: 'link' | 'danger'
  disabled?: boolean
  onPress: () => void
}

export interface ProTableColumn<TRow> {
  id: string
  header: ReactNode
  headerLabel?: string
  cell: (row: TRow, rowIndex: number) => ReactNode
  isRowHeader?: boolean
  enableHiding?: boolean
  sortable?: boolean
  sortField?: string
  /** 固定列位置：'left' 固定左侧，'right' 固定右侧；id === 'actions' 未显式指定时默认固定在右侧 */
  fixed?: ProTableColumnFixed | false
  headerClassName?: string
  cellClassName?: string
}

function resolveColumnFixed<TRow>(spec: ProTableColumn<TRow> | undefined): ProTableColumnFixed | undefined {
  if (!spec || spec.fixed === false) {
    return undefined
  }
  if (spec.fixed === 'left' || spec.fixed === 'right') {
    return spec.fixed
  }
  if (spec.id === 'actions') {
    return 'right'
  }
  return undefined
}

export interface ProTablePaginationProps {
  page: number
  pageSize: number
  total: number
  pageSizeOptions?: readonly number[]
  onChange: (next: { page: number; page_size: number }) => void
}

export interface ProTableProps<TRow extends RowData> {
  title: string
  description?: string
  ariaLabel: string
  columns: readonly ProTableColumn<TRow>[]
  data: readonly TRow[]
  getRowId: (row: TRow) => string
  total?: number
  totalLabel?: (total: number) => string
  isLoading?: boolean
  loadingText?: string
  isFetching?: boolean
  isRefreshDisabled?: boolean
  errorMessage?: string | null
  onRefresh?: () => void
  primaryActions?: ReactNode
  secondaryActions?: ReactNode
  emptyState?: ReactNode
  pagination?: ProTablePaginationProps
  /** 受控服务端排序值（约定：field 升序，-field 降序，null/undefined 默认排序） */
  sort?: string | null
  onSortChange?: (nextSort: string | null) => void
  defaultDensity?: ProTableDensity
  minTableWidthClassName?: string
  getRowTone?: (row: TRow) => 'default' | 'danger'
  selectable?: boolean
  selectedRowIds?: readonly string[]
  onSelectedRowIdsChange?: (selectedIds: string[]) => void
  batchActions?: (selectedIds: string[], clearSelection: () => void) => ReactNode
  activeRowId?: string | null
  onRowClick?: (row: TRow) => void
  maxBodyHeightClassName?: string
}

const proTableFeatures = tableFeatures({
  columnVisibilityFeature,
  rowSortingFeature,
  rowSelectionFeature,
})

const DEFAULT_PAGE_SIZE_OPTIONS = [10, 20, 50, 100] as const

const DENSITY_ROW_HEIGHT: Readonly<Record<ProTableDensity, number>> = {
  comfortable: 52,
  default: 44,
  compact: 36,
}

const DENSITY_CELL_PADDING: Readonly<Record<ProTableDensity, string>> = {
  comfortable: 'py-3.5',
  default: 'py-2.5',
  compact: 'py-1.5',
}

const DENSITY_OPTIONS: ReadonlyArray<{ key: ProTableDensity; label: string }> = [
  { key: 'comfortable', label: '宽松' },
  { key: 'default', label: '默认' },
  { key: 'compact', label: '紧凑' },
]

const STATUS_DOT_CLASSES: Readonly<Record<ProStatusTone, string>> = {
  success: 'bg-success',
  warning: 'bg-warning',
  danger: 'bg-danger',
  accent: 'bg-accent',
  muted: 'bg-muted',
}

type PaginationToken = number | 'ellipsis-left' | 'ellipsis-right'

function buildPaginationTokens(currentPage: number, totalPages: number): PaginationToken[] {
  if (totalPages <= 7) {
    return Array.from({ length: totalPages }, (_, index) => index + 1)
  }

  const tokens: PaginationToken[] = [1]
  if (currentPage > 3) {
    tokens.push('ellipsis-left')
  }

  const start = Math.max(2, currentPage - 1)
  const end = Math.min(totalPages - 1, currentPage + 1)
  for (let pageNumber = start; pageNumber <= end; pageNumber += 1) {
    tokens.push(pageNumber)
  }

  if (currentPage < totalPages - 2) {
    tokens.push('ellipsis-right')
  }

  tokens.push(totalPages)
  return tokens
}

function parseServerSort(sort: string | null | undefined, columns: readonly ProTableColumn<never>[]): SortingState {
  if (!sort) {
    return []
  }
  const desc = sort.startsWith('-')
  const rawField = desc ? sort.slice(1) : sort
  const matched = columns.find((col) => (col.sortField ?? col.id) === rawField)
  if (!matched) {
    return []
  }
  return [{ id: matched.id, desc }]
}

export function ProStatusDot({ tone, label }: { tone: ProStatusTone; label: ReactNode }) {
  return (
    <span className="inline-flex items-center gap-2 text-xs whitespace-nowrap text-foreground">
      <span aria-hidden="true" className={`size-1.5 shrink-0 rounded-full ${STATUS_DOT_CLASSES[tone]}`} />
      <span>{label}</span>
    </span>
  )
}

export function ProChip({
  tone = 'default',
  children,
  className = '',
}: {
  tone?: ProChipColor
  children: ReactNode
  className?: string
}) {
  return (
    <Chip color={tone} size="sm" variant="soft" className={`shrink-0 rounded-sm whitespace-nowrap ${className}`.trim()}>
      <Chip.Label>{children}</Chip.Label>
    </Chip>
  )
}

export function ProRowActions({ items }: { items: readonly ProRowActionItem[] }) {
  if (items.length === 0) {
    return <span className="text-xs whitespace-nowrap text-muted">{EMPTY_DISPLAY}</span>
  }

  return (
    <div className="inline-flex flex-nowrap items-center gap-1.5 whitespace-nowrap">
      {items.map((item) => (
        <Button
          key={item.key}
          size="sm"
          variant="ghost"
          isDisabled={item.disabled}
          className={`shrink-0 px-2 whitespace-nowrap ${item.tone === 'danger' ? 'text-danger' : 'text-link'}`}
          onPress={item.onPress}
        >
          {item.label}
        </Button>
      ))}
    </div>
  )
}

interface ProTableCellMeta<TRow> {
  spec: ProTableColumn<TRow>
}

export function ProTable<TRow extends RowData>({
  title,
  description,
  ariaLabel,
  columns,
  data,
  getRowId,
  total,
  totalLabel,
  isLoading = false,
  loadingText = '正在加载列表数据…',
  isFetching = false,
  isRefreshDisabled = false,
  errorMessage = null,
  onRefresh,
  primaryActions,
  secondaryActions,
  emptyState,
  pagination,
  sort,
  onSortChange,
  defaultDensity = 'default',
  minTableWidthClassName = 'min-w-[760px]',
  getRowTone,
  selectable = false,
  selectedRowIds,
  onSelectedRowIdsChange,
  batchActions,
  activeRowId = null,
  onRowClick,
  maxBodyHeightClassName,
}: ProTableProps<TRow>) {
  const tableInstanceId = useId()
  const scrollContainerRef = useRef<HTMLDivElement>(null)

  const [density, setDensity] = useState<ProTableDensity>(defaultDensity)
  const [columnVisibility, setColumnVisibility] = useState<ColumnVisibilityState>({})
  const [internalRowSelection, setInternalRowSelection] = useState<RowSelectionState>({})

  const sortingState = useMemo(
    () => parseServerSort(sort, columns as readonly ProTableColumn<never>[]),
    [columns, sort],
  )

  const effectiveRowSelection = useMemo<RowSelectionState>(() => {
    if (selectedRowIds === undefined) {
      return internalRowSelection
    }
    const map: RowSelectionState = {}
    for (const id of selectedRowIds) {
      map[id] = true
    }
    return map
  }, [internalRowSelection, selectedRowIds])

  const stableData = useMemo(() => [...data], [data])

  const tanstackColumns = useMemo<ColumnDef<typeof proTableFeatures, TRow>[]>(
    () =>
      columns.map((spec) => ({
        id: spec.id,
        header: () => spec.header,
        accessorFn: (row) => getRowId(row),
        cell: (info) => spec.cell(info.row.original, info.row.index),
        enableHiding: spec.enableHiding ?? (!spec.isRowHeader && spec.id !== 'actions'),
        enableSorting: Boolean(spec.sortable),
        meta: { spec } satisfies ProTableCellMeta<TRow>,
      })),
    [columns, getRowId],
  )

  const table = useTable({
    features: proTableFeatures,
    columns: tanstackColumns,
    data: stableData,
    getRowId: (row) => getRowId(row),
    manualSorting: true,
    state: {
      columnVisibility,
      sorting: sortingState,
      rowSelection: effectiveRowSelection,
    },
    onColumnVisibilityChange: setColumnVisibility,
    onRowSelectionChange: (updater) => {
      const next = typeof updater === 'function' ? updater(effectiveRowSelection) : updater
      if (selectedRowIds === undefined) {
        setInternalRowSelection(next)
      }
      onSelectedRowIdsChange?.(Object.keys(next).filter((key) => Boolean(next[key])))
    },
  })

  const rows = table.getRowModel().rows
  const rowHeight = DENSITY_ROW_HEIGHT[density]
  const cellPaddingClass = DENSITY_CELL_PADDING[density]

  // eslint-disable-next-line react-hooks/incompatible-library
  const rowVirtualizer = useVirtualizer({
    count: rows.length,
    getScrollElement: () => scrollContainerRef.current,
    estimateSize: () => rowHeight,
    getItemKey: (index) => rows[index]?.id ?? index,
    overscan: 12,
  })

  const virtualItems = rowVirtualizer.getVirtualItems()
  const useVirtualSlices =
    Boolean(maxBodyHeightClassName) && rows.length > 0 && virtualItems.length > 0 && virtualItems.length < rows.length
  const renderedRows = useVirtualSlices
    ? virtualItems.flatMap((item) => {
        const matchedRow = rows[item.index]
        return matchedRow ? [matchedRow] : []
      })
    : rows
  const paddingTop = useVirtualSlices && virtualItems.length > 0 ? (virtualItems[0]?.start ?? 0) : 0
  const paddingBottom =
    useVirtualSlices && virtualItems.length > 0
      ? Math.max(0, rowVirtualizer.getTotalSize() - (virtualItems.at(-1)?.end ?? 0))
      : 0

  const hideableColumns = table.getAllLeafColumns().filter((col) => col.getCanHide())
  const visibleLeafColumns = table.getVisibleLeafColumns()
  const totalVisibleCols = visibleLeafColumns.length + (selectable ? 1 : 0)

  const { pingLeft, pingRight } = useTableScrollPing(
    scrollContainerRef,
    `${String(totalVisibleCols)}|${String(rows.length)}|${density}|${String(isLoading)}`,
  )

  const selectedIdsList = Object.keys(effectiveRowSelection).filter((key) => Boolean(effectiveRowSelection[key]))
  const clearSelection = () => {
    if (selectedRowIds === undefined) {
      setInternalRowSelection({})
    }
    onSelectedRowIdsChange?.([])
  }

  const effectiveTotal = pagination?.total ?? total
  const formattedTotalText =
    effectiveTotal !== undefined
      ? totalLabel
        ? totalLabel(effectiveTotal)
        : `共 ${formatNumber(effectiveTotal)} 条`
      : null

  const handleToggleSort = (spec: ProTableColumn<TRow>) => {
    if (!spec.sortable || !onSortChange) {
      return
    }
    const field = spec.sortField ?? spec.id
    const current = sort ?? null
    if (current === field) {
      onSortChange(`-${field}`)
      return
    }
    if (current === `-${field}`) {
      onSortChange(null)
      return
    }
    onSortChange(field)
  }

  const totalPages = pagination ? Math.max(1, Math.ceil(pagination.total / pagination.pageSize)) : 1
  const paginationTokens = pagination ? buildPaginationTokens(pagination.page, totalPages) : []
  const baseSizeOptions = pagination?.pageSizeOptions ?? DEFAULT_PAGE_SIZE_OPTIONS
  const pageSizeOptions =
    pagination && !baseSizeOptions.includes(pagination.pageSize)
      ? [...baseSizeOptions, pagination.pageSize].sort((a, b) => a - b)
      : [...baseSizeOptions]

  return (
    <Card className="min-w-0 overflow-hidden rounded-lg border border-separator bg-surface p-0">
      <div className="flex flex-wrap items-center justify-between gap-3 border-b border-separator px-4 py-3">
        <div className="flex min-w-0 flex-col gap-0.5">
          <div className="flex flex-wrap items-center gap-2.5">
            <h2 className="text-base font-semibold text-foreground">{title}</h2>
            {formattedTotalText !== null && !isLoading && errorMessage === null ? (
              <span className="text-xs text-muted tabular-nums">{formattedTotalText}</span>
            ) : null}
          </div>
          {description ? <p className="text-xs text-muted">{description}</p> : null}
        </div>

        <div className="flex flex-wrap items-center gap-2">
          {secondaryActions}
          {primaryActions}

          {onRefresh ? (
            <Button
              size="sm"
              variant="outline"
              isDisabled={isFetching || isRefreshDisabled}
              onPress={() => {
                onRefresh()
              }}
            >
              <RefreshCw className={`size-3.5 ${isFetching ? 'animate-spin' : ''}`} aria-hidden="true" />
              刷新
            </Button>
          ) : null}

          <Dropdown>
            <Button isIconOnly size="sm" variant="outline" aria-label="表格密度">
              <Rows3 className="size-3.5" aria-hidden="true" />
            </Button>
            <Dropdown.Popover className="min-w-[132px]">
              <Dropdown.Menu
                aria-label="选择表格密度"
                selectionMode="single"
                selectedKeys={new Set([density])}
                onSelectionChange={(keys) => {
                  const selected = Array.from(keys)[0]
                  if (selected === 'comfortable' || selected === 'default' || selected === 'compact') {
                    setDensity(selected)
                  }
                }}
              >
                <Dropdown.Section>
                  <Header>表格密度</Header>
                  {DENSITY_OPTIONS.map((opt) => (
                    <Dropdown.Item key={opt.key} id={opt.key} textValue={opt.label}>
                      <Dropdown.ItemIndicator />
                      <Label>{opt.label}</Label>
                    </Dropdown.Item>
                  ))}
                </Dropdown.Section>
              </Dropdown.Menu>
            </Dropdown.Popover>
          </Dropdown>

          {hideableColumns.length > 0 ? (
            <Popover>
              <Button isIconOnly size="sm" variant="outline" aria-label="列设置">
                <Columns3 className="size-3.5" aria-hidden="true" />
              </Button>
              <Popover.Content placement="bottom end" className="w-56">
                <Popover.Dialog className="p-3">
                  <div className="mb-2 flex items-center justify-between border-b border-separator pb-2">
                    <Popover.Heading className="text-xs font-semibold text-foreground">列展示设置</Popover.Heading>
                    <button
                      type="button"
                      onClick={() => {
                        setColumnVisibility({})
                      }}
                      className="rounded-sm px-1.5 py-0.5 text-xs text-link transition-colors hover:bg-surface-secondary focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent motion-reduce:transition-none"
                    >
                      重置列
                    </button>
                  </div>
                  <div className="flex max-h-64 flex-col gap-2 overflow-y-auto overscroll-contain">
                    {hideableColumns.map((column) => {
                      const meta = column.columnDef.meta as ProTableCellMeta<TRow> | undefined
                      const labelText =
                        meta?.spec.headerLabel ?? (typeof meta?.spec.header === 'string' ? meta.spec.header : column.id)
                      const isVisible = columnVisibility[column.id] !== false
                      return (
                        <Checkbox
                          key={column.id}
                          isSelected={isVisible}
                          onChange={(checked) => {
                            column.toggleVisibility(checked)
                          }}
                        >
                          <Checkbox.Content className="text-xs text-foreground">
                            <Checkbox.Control>
                              <Checkbox.Indicator />
                            </Checkbox.Control>
                            {labelText}
                          </Checkbox.Content>
                        </Checkbox>
                      )
                    })}
                  </div>
                </Popover.Dialog>
              </Popover.Content>
            </Popover>
          ) : null}
        </div>
      </div>

      {selectable && selectedIdsList.length > 0 ? (
        <div
          role="region"
          aria-label="批量选择操作栏"
          className="flex flex-wrap items-center justify-between gap-2 border-b border-accent-border bg-accent-soft px-4 py-2 text-xs text-accent-soft-foreground"
        >
          <span className="font-medium tabular-nums">已选择 {formatNumber(selectedIdsList.length)} 项</span>
          <div className="flex flex-wrap items-center gap-2">
            {batchActions?.(selectedIdsList, clearSelection)}
            <Button size="sm" variant="ghost" className="text-link" onPress={clearSelection}>
              取消选择
            </Button>
          </div>
        </div>
      ) : null}

      {isLoading ? (
        <div className="flex min-h-60 flex-col items-center justify-center gap-3 py-12">
          <Spinner size="md" />
          <p className="text-sm text-muted">{loadingText}</p>
        </div>
      ) : errorMessage !== null ? (
        <div className="p-6">
          <Alert status="danger">
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Title>加载失败</Alert.Title>
              <Alert.Description>{errorMessage}</Alert.Description>
            </Alert.Content>
            {onRefresh ? (
              <Button
                size="sm"
                variant="outline"
                onPress={() => {
                  onRefresh()
                }}
              >
                重试
              </Button>
            ) : null}
          </Alert>
        </div>
      ) : (
        <>
          <div
            ref={scrollContainerRef}
            data-table-scroll="true"
            data-ping-left={pingLeft ? 'true' : 'false'}
            data-ping-right={pingRight ? 'true' : 'false'}
            className={`relative w-full overflow-x-auto ${maxBodyHeightClassName ?? ''}`.trim()}
          >
            <table
              role="grid"
              aria-label={ariaLabel}
              data-density={density}
              className={`w-full border-separate border-spacing-0 text-left text-[13px] ${minTableWidthClassName}`}
            >
              <thead>
                {table.getHeaderGroups().map((headerGroup) => {
                  const visibleHeaders = headerGroup.headers
                  const firstFixedRightIndex = visibleHeaders.findIndex((h) => {
                    const meta = h.column.columnDef.meta as ProTableCellMeta<TRow> | undefined
                    return resolveColumnFixed(meta?.spec) === 'right'
                  })
                  let lastFixedLeftIndex = -1
                  for (let idx = 0; idx < visibleHeaders.length; idx += 1) {
                    const meta = visibleHeaders[idx]?.column.columnDef.meta as ProTableCellMeta<TRow> | undefined
                    if (resolveColumnFixed(meta?.spec) === 'left') {
                      lastFixedLeftIndex = idx
                    }
                  }
                  return (
                    <tr key={headerGroup.id} role="row" className="h-10 bg-surface-secondary">
                      {selectable ? (
                        <th
                          role="columnheader"
                          className="w-10 border-b border-separator bg-surface-secondary px-3 py-2"
                        >
                          <Checkbox
                            aria-label="全选当前页"
                            isSelected={table.getIsAllRowsSelected()}
                            isIndeterminate={table.getIsSomeRowsSelected()}
                            onChange={(checked) => {
                              table.toggleAllRowsSelected(checked)
                            }}
                          >
                            <Checkbox.Content>
                              <Checkbox.Control>
                                <Checkbox.Indicator />
                              </Checkbox.Control>
                            </Checkbox.Content>
                          </Checkbox>
                        </th>
                      ) : null}

                      {visibleHeaders.map((header, headerIndex) => {
                        const meta = header.column.columnDef.meta as ProTableCellMeta<TRow> | undefined
                        const spec = meta?.spec
                        const fixed = resolveColumnFixed(spec)
                        const isLastHeader = headerIndex === visibleHeaders.length - 1
                        const stickyEdge =
                          fixed === 'right' && headerIndex === firstFixedRightIndex
                            ? 'right'
                            : fixed === 'left' && headerIndex === lastFixedLeftIndex
                              ? 'left'
                              : undefined
                        const stickyHeaderClass =
                          fixed === 'right'
                            ? 'sticky right-0 z-20 w-px min-w-[88px] bg-clip-padding px-4'
                            : fixed === 'left'
                              ? 'sticky left-0 z-20 bg-clip-padding px-3'
                              : 'relative px-3'
                        const sortField = spec?.sortField ?? header.column.id
                        const isAsc = sort === sortField
                        const isDesc = sort === `-${sortField}`
                        const ariaSort = spec?.sortable
                          ? isAsc
                            ? 'ascending'
                            : isDesc
                              ? 'descending'
                              : 'none'
                          : undefined

                        return (
                          <th
                            key={header.id}
                            role="columnheader"
                            aria-sort={ariaSort}
                            data-sticky-edge={stickyEdge}
                            className={`${stickyHeaderClass} border-b border-separator bg-surface-secondary py-2 text-[13px] font-semibold whitespace-nowrap text-foreground select-none ${spec?.headerClassName ?? ''}`.trim()}
                          >
                            <div className="flex items-center justify-between gap-1.5">
                              {spec?.sortable && onSortChange ? (
                                <button
                                  type="button"
                                  onClick={() => {
                                    handleToggleSort(spec)
                                  }}
                                  className="inline-flex items-center gap-1 rounded-sm text-left font-semibold text-foreground transition-colors hover:text-link focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent motion-reduce:transition-none"
                                >
                                  <span>{header.isPlaceholder ? null : <table.FlexRender header={header} />}</span>
                                  {isAsc ? (
                                    <ArrowUp className="size-3.5 text-link" aria-hidden="true" />
                                  ) : isDesc ? (
                                    <ArrowDown className="size-3.5 text-link" aria-hidden="true" />
                                  ) : (
                                    <ArrowUpDown className="size-3.5 text-muted" aria-hidden="true" />
                                  )}
                                </button>
                              ) : (
                                <span>{header.isPlaceholder ? null : <table.FlexRender header={header} />}</span>
                              )}

                              {!isLastHeader ? (
                                <span aria-hidden="true" className="h-4 w-px shrink-0 bg-separator" />
                              ) : null}
                            </div>
                          </th>
                        )
                      })}
                    </tr>
                  )
                })}
              </thead>

              <tbody>
                {rows.length === 0 ? (
                  <tr role="row">
                    <td role="gridcell" colSpan={Math.max(1, totalVisibleCols)} className="px-4 py-12">
                      {emptyState ?? (
                        <div className="flex flex-col items-center justify-center gap-1.5 text-center">
                          <p className="text-sm font-medium text-foreground">暂无数据</p>
                          <p className="text-xs text-muted">当前条件下没有匹配的记录</p>
                        </div>
                      )}
                    </td>
                  </tr>
                ) : (
                  <>
                    {paddingTop > 0 ? (
                      <tr role="presentation" aria-hidden="true">
                        <td
                          colSpan={Math.max(1, totalVisibleCols)}
                          style={{ height: `${String(paddingTop)}px`, padding: 0 }}
                        />
                      </tr>
                    ) : null}

                    {renderedRows.map((row) => {
                      const visibleCells = row.getVisibleCells()
                      const firstFixedRightIndex = visibleCells.findIndex((c) => {
                        const meta = c.column.columnDef.meta as ProTableCellMeta<TRow> | undefined
                        return resolveColumnFixed(meta?.spec) === 'right'
                      })
                      let lastFixedLeftIndex = -1
                      for (let idx = 0; idx < visibleCells.length; idx += 1) {
                        const meta = visibleCells[idx]?.column.columnDef.meta as ProTableCellMeta<TRow> | undefined
                        if (resolveColumnFixed(meta?.spec) === 'left') {
                          lastFixedLeftIndex = idx
                        }
                      }
                      const rowHeaderCell =
                        visibleCells.find((cell) => {
                          const meta = cell.column.columnDef.meta as ProTableCellMeta<TRow> | undefined
                          return meta?.spec.isRowHeader === true
                        }) ?? visibleCells[0]
                      const rowHeaderDomId = rowHeaderCell ? `${tableInstanceId}-rh-${row.id}` : undefined
                      const isSelected = Boolean(effectiveRowSelection[row.id])
                      const isActive = activeRowId !== null && row.id === activeRowId
                      const rowTone = getRowTone?.(row.original) ?? 'default'

                      const rowBgClass =
                        isSelected || isActive
                          ? 'bg-accent-soft'
                          : rowTone === 'danger'
                            ? 'bg-danger-soft hover:bg-danger-soft'
                            : 'bg-surface hover:bg-surface-secondary'

                      const stickyCellBgClass =
                        isSelected || isActive
                          ? 'bg-accent-soft'
                          : rowTone === 'danger'
                            ? 'bg-danger-soft'
                            : 'bg-surface group-hover/tr:bg-surface-secondary'

                      return (
                        <tr
                          key={row.id}
                          role="row"
                          aria-labelledby={rowHeaderDomId}
                          aria-selected={isSelected || isActive ? true : undefined}
                          data-selected={isSelected || isActive ? 'true' : undefined}
                          data-row-tone={rowTone === 'danger' ? 'danger' : undefined}
                          onClick={
                            onRowClick
                              ? () => {
                                  onRowClick(row.original)
                                }
                              : undefined
                          }
                          style={{ minHeight: `${String(rowHeight)}px` }}
                          className={`group/tr transition-colors motion-reduce:transition-none ${
                            onRowClick ? 'cursor-pointer' : ''
                          } ${rowBgClass}`}
                        >
                          {selectable ? (
                            <td
                              role="gridcell"
                              className={`w-10 border-b border-separator px-3 group-last/tr:border-b-0 ${cellPaddingClass}`}
                            >
                              <Checkbox
                                aria-label={`选择行 ${row.id}`}
                                isSelected={isSelected}
                                onChange={(checked) => {
                                  row.toggleSelected(checked)
                                }}
                              >
                                <Checkbox.Content>
                                  <Checkbox.Control>
                                    <Checkbox.Indicator />
                                  </Checkbox.Control>
                                </Checkbox.Content>
                              </Checkbox>
                            </td>
                          ) : null}

                          {visibleCells.map((cell, cellIndex) => {
                            const meta = cell.column.columnDef.meta as ProTableCellMeta<TRow> | undefined
                            const spec = meta?.spec
                            const fixed = resolveColumnFixed(spec)
                            const isHeaderCell = rowHeaderCell?.id === cell.id
                            const stickyEdge =
                              fixed === 'right' && cellIndex === firstFixedRightIndex
                                ? 'right'
                                : fixed === 'left' && cellIndex === lastFixedLeftIndex
                                  ? 'left'
                                  : undefined
                            const stickyCellClass =
                              fixed === 'right'
                                ? `sticky right-0 z-10 w-px min-w-[88px] bg-clip-padding px-4 whitespace-nowrap transition-colors motion-reduce:transition-none ${stickyCellBgClass}`
                                : fixed === 'left'
                                  ? `sticky left-0 z-10 bg-clip-padding px-3 whitespace-nowrap transition-colors motion-reduce:transition-none ${stickyCellBgClass}`
                                  : 'px-3'

                            return (
                              <td
                                key={cell.id}
                                id={isHeaderCell ? rowHeaderDomId : undefined}
                                role={isHeaderCell ? 'rowheader' : 'gridcell'}
                                data-sticky-edge={stickyEdge}
                                className={`border-b border-separator align-middle group-last/tr:border-b-0 ${stickyCellClass} ${cellPaddingClass} ${spec?.cellClassName ?? ''}`.trim()}
                              >
                                <table.FlexRender cell={cell} />
                              </td>
                            )
                          })}
                        </tr>
                      )
                    })}

                    {paddingBottom > 0 ? (
                      <tr role="presentation" aria-hidden="true">
                        <td
                          colSpan={Math.max(1, totalVisibleCols)}
                          style={{ height: `${String(paddingBottom)}px`, padding: 0 }}
                        />
                      </tr>
                    ) : null}
                  </>
                )}
              </tbody>
            </table>
          </div>

          {pagination ? (
            <div className="flex flex-wrap items-center justify-between gap-3 border-t border-separator px-4 py-3">
              <div className="flex flex-wrap items-center gap-3">
                <span className="text-xs text-muted tabular-nums">
                  共 {formatNumber(pagination.total)} 条，第 {formatNumber(pagination.page)} /{' '}
                  {formatNumber(totalPages)} 页
                </span>

                <ProSelect
                  aria-label="每页条数"
                  className="w-[116px]"
                  fullWidth={false}
                  searchable={false}
                  value={String(pagination.pageSize)}
                  options={pageSizeOptions.map((option) => ({
                    value: String(option),
                    label: `${String(option)} 条/页`,
                  }))}
                  onChange={(value) => {
                    const nextSize = Number.parseInt(value, 10)
                    if (Number.isSafeInteger(nextSize) && nextSize >= 1 && nextSize !== pagination.pageSize) {
                      pagination.onChange({ page: 1, page_size: nextSize })
                    }
                  }}
                />
              </div>

              <Pagination size="sm" className="w-auto max-w-full">
                <Pagination.Content className="flex-wrap">
                  <Pagination.Item>
                    <Pagination.Previous
                      isDisabled={pagination.page <= 1}
                      onPress={() => {
                        const clamped = Math.min(Math.max(1, pagination.page - 1), totalPages)
                        if (clamped !== pagination.page) {
                          pagination.onChange({ page: clamped, page_size: pagination.pageSize })
                        }
                      }}
                    >
                      <Pagination.PreviousIcon />
                      <span>上一页</span>
                    </Pagination.Previous>
                  </Pagination.Item>

                  {paginationTokens.map((token) =>
                    typeof token === 'number' ? (
                      <Pagination.Item key={token}>
                        <Pagination.Link
                          isActive={token === pagination.page}
                          className="tabular-nums"
                          onPress={() => {
                            if (token !== pagination.page) {
                              pagination.onChange({ page: token, page_size: pagination.pageSize })
                            }
                          }}
                        >
                          {token}
                        </Pagination.Link>
                      </Pagination.Item>
                    ) : (
                      <Pagination.Item key={token}>
                        <Pagination.Ellipsis />
                      </Pagination.Item>
                    ),
                  )}

                  <Pagination.Item>
                    <Pagination.Next
                      isDisabled={pagination.page >= totalPages}
                      onPress={() => {
                        const clamped = Math.min(Math.max(1, pagination.page + 1), totalPages)
                        if (clamped !== pagination.page) {
                          pagination.onChange({ page: clamped, page_size: pagination.pageSize })
                        }
                      }}
                    >
                      <span>下一页</span>
                      <Pagination.NextIcon />
                    </Pagination.Next>
                  </Pagination.Item>
                </Pagination.Content>
              </Pagination>
            </div>
          ) : null}
        </>
      )}
    </Card>
  )
}
