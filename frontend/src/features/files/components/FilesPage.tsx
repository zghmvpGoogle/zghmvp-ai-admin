import { Alert, Card, CloseButton, Input, Label, Meter, Spinner } from '@heroui/react'
import { FolderOpen, HardDrive } from 'lucide-react'
import { useMemo, useState } from 'react'

import { FileCategory, FileStatus, type StorageCategoryUsageItem, type TenantFileListItem } from '@/api/generated/model'
import {
  ProChip,
  ProStatusDot,
  ProTable,
  QueryFilter,
  type ProTableColumn,
  type QueryFilterItem,
} from '@/components/common'
import {
  FILE_CATEGORY_LABELS,
  FILE_STATUS_META,
  FILES_DEFAULT_PAGE,
  FILES_PAGE_SIZE_OPTIONS,
} from '@/features/files/constants'
import { useTenantFilesListQuery, useTenantStorageUsageQuery } from '@/features/files/hooks'
import {
  fileSortToProTableSort,
  proTableSortToFileSort,
  toListTenantFilesApiParams,
  type FilesSearchParams,
} from '@/features/files/utils/search-params'
import { EMPTY_DISPLAY, formatBytes, formatDateTime, formatNumber, formatPercent } from '@/lib/format'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface FilesPageProps {
  search: FilesSearchParams
  sessionManager?: SessionManager
  onSearchChange: (next: FilesSearchParams) => void
}

function resolveMeterColor(ratio: number): 'accent' | 'warning' | 'danger' {
  if (ratio >= 0.9) {
    return 'danger'
  }
  if (ratio >= 0.75) {
    return 'warning'
  }
  return 'accent'
}

interface FilesFilterBarProps {
  search: FilesSearchParams
  isSubmitting: boolean
  onValidationError: (message: string) => void
  onApply: (next: FilesSearchParams) => void
  onReset: () => void
}

function FilesFilterBar({ search, isSubmitting, onValidationError, onApply, onReset }: FilesFilterBarProps) {
  const [draftCategory, setDraftCategory] = useState<string>(search.category ?? '')
  const [draftStatus, setDraftStatus] = useState<string>(search.status ?? '')
  const [draftKeyword, setDraftKeyword] = useState<string>(search.keyword ?? '')
  const [draftFrom, setDraftFrom] = useState<string>(search.created_from ?? '')
  const [draftTo, setDraftTo] = useState<string>(search.created_to ?? '')

  const filterItems = useMemo<readonly QueryFilterItem[]>(
    () => [
      {
        key: 'keyword',
        label: '文件名',
        htmlFor: 'filter-file-keyword',
        className: 'min-w-[200px]',
        content: (
          <Input
            id="filter-file-keyword"
            value={draftKeyword}
            onChange={(e) => {
              setDraftKeyword(e.target.value)
            }}
            placeholder="按原始文件名搜索"
            className="h-8 text-xs"
          />
        ),
      },
      {
        key: 'category',
        label: '文件类别',
        htmlFor: 'filter-file-category',
        className: 'min-w-[160px]',
        content: (
          <select
            id="filter-file-category"
            aria-label="文件类别"
            value={draftCategory}
            onChange={(e) => {
              setDraftCategory(e.target.value)
            }}
            className="h-8 w-full rounded-md border border-border bg-surface px-2.5 text-xs text-foreground focus-visible:outline-2 focus-visible:outline-accent"
          >
            <option value="">全部类别</option>
            {Object.values(FileCategory).map((category) => (
              <option key={category} value={category}>
                {FILE_CATEGORY_LABELS[category]}
              </option>
            ))}
          </select>
        ),
      },
      {
        key: 'status',
        label: '文件状态',
        htmlFor: 'filter-file-status',
        className: 'min-w-[150px]',
        content: (
          <select
            id="filter-file-status"
            aria-label="文件状态"
            value={draftStatus}
            onChange={(e) => {
              setDraftStatus(e.target.value)
            }}
            className="h-8 w-full rounded-md border border-border bg-surface px-2.5 text-xs text-foreground focus-visible:outline-2 focus-visible:outline-accent"
          >
            <option value="">全部状态</option>
            {Object.values(FileStatus).map((status) => (
              <option key={status} value={status}>
                {FILE_STATUS_META[status].label}
              </option>
            ))}
          </select>
        ),
      },
      {
        key: 'created_from',
        label: '创建起始日期',
        htmlFor: 'filter-file-from',
        className: 'min-w-[156px]',
        content: (
          <input
            id="filter-file-from"
            type="date"
            aria-label="创建起始日期"
            value={draftFrom}
            onChange={(e) => {
              setDraftFrom(e.target.value)
            }}
            className="h-8 w-full rounded-md border border-border bg-surface px-2.5 text-xs text-foreground focus-visible:outline-2 focus-visible:outline-accent"
          />
        ),
      },
      {
        key: 'created_to',
        label: '创建截止日期',
        htmlFor: 'filter-file-to',
        className: 'min-w-[156px]',
        content: (
          <input
            id="filter-file-to"
            type="date"
            aria-label="创建截止日期"
            value={draftTo}
            onChange={(e) => {
              setDraftTo(e.target.value)
            }}
            className="h-8 w-full rounded-md border border-border bg-surface px-2.5 text-xs text-foreground focus-visible:outline-2 focus-visible:outline-accent"
          />
        ),
      },
    ],
    [draftCategory, draftFrom, draftKeyword, draftStatus, draftTo],
  )

  return (
    <QueryFilter
      ariaLabel="文件筛选条件"
      items={filterItems}
      defaultVisibleCount={4}
      isSubmitting={isSubmitting}
      onSearch={() => {
        if (draftFrom && draftTo && draftFrom > draftTo) {
          onValidationError('创建起始日期不能晚于截止日期')
          return
        }
        const validCategory = Object.values(FileCategory).includes(draftCategory as FileCategory)
          ? (draftCategory as FileCategory)
          : undefined
        const validStatus = Object.values(FileStatus).includes(draftStatus as FileStatus)
          ? (draftStatus as FileStatus)
          : undefined
        const trimmedKeyword = draftKeyword.trim()

        onApply({
          page: FILES_DEFAULT_PAGE,
          page_size: search.page_size,
          ...(search.sort ? { sort: search.sort } : {}),
          ...(validCategory ? { category: validCategory } : {}),
          ...(validStatus ? { status: validStatus } : {}),
          ...(trimmedKeyword ? { keyword: trimmedKeyword } : {}),
          ...(draftFrom ? { created_from: draftFrom } : {}),
          ...(draftTo ? { created_to: draftTo } : {}),
        })
      }}
      onReset={() => {
        setDraftCategory('')
        setDraftStatus('')
        setDraftKeyword('')
        setDraftFrom('')
        setDraftTo('')
        onReset()
      }}
    />
  )
}

export function FilesPage({ search, sessionManager = defaultSessionManager, onSearchChange }: FilesPageProps) {
  const [validationError, setValidationError] = useState<string | null>(null)
  const apiParams = useMemo(() => toListTenantFilesApiParams(search), [search])

  const usageQuery = useTenantStorageUsageQuery(sessionManager)
  const filesQuery = useTenantFilesListQuery(apiParams, sessionManager)

  const usageData = usageQuery.data?.status === 200 ? usageQuery.data.data : undefined
  const listData = filesQuery.data?.status === 200 ? filesQuery.data.data : undefined
  const items: TenantFileListItem[] = listData?.items ?? []
  const total = listData?.total ?? 0
  const effectivePageSize = listData?.page_size ?? search.page_size

  const usageRatio =
    usageData && usageData.quota_bytes > 0 ? Math.min(1, usageData.used_bytes / usageData.quota_bytes) : 0
  const usagePercentValue = Math.round(usageRatio * 100)
  const categories: readonly StorageCategoryUsageItem[] = usageData?.by_category ?? []

  const columns = useMemo<readonly ProTableColumn<TenantFileListItem>[]>(
    () => [
      {
        id: 'original_name',
        header: '文件名',
        isRowHeader: true,
        headerClassName: 'whitespace-nowrap min-w-[220px]',
        cellClassName: 'min-w-[220px]',
        cell: (file) => (
          <div className="flex items-center gap-2">
            <span className="truncate font-medium text-foreground" title={file.original_name}>
              {file.original_name}
            </span>
            {file.extension ? (
              <span className="shrink-0 rounded-xs border border-separator bg-surface-secondary px-1.5 py-0.5 font-mono text-[11px] text-muted uppercase">
                {file.extension}
              </span>
            ) : null}
          </div>
        ),
      },
      {
        id: 'category',
        header: '类别',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap',
        cell: (file) => <ProChip tone="accent">{FILE_CATEGORY_LABELS[file.category]}</ProChip>,
      },
      {
        id: 'owner',
        header: '所有者',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap text-foreground',
        cell: (file) => (
          <div className="flex items-center gap-1.5">
            <span>{file.owner.display_name}</span>
            {file.owner.employee_no ? (
              <span className="font-mono text-xs text-muted">（{file.owner.employee_no}）</span>
            ) : null}
          </div>
        ),
      },
      {
        id: 'size_bytes',
        header: '大小',
        sortable: true,
        sortField: 'size_bytes',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap text-xs text-foreground tabular-nums',
        cell: (file) => formatBytes(file.size_bytes),
      },
      {
        id: 'status',
        header: '状态',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap',
        cell: (file) => {
          const meta = FILE_STATUS_META[file.status]
          return (
            <div className="inline-flex items-center gap-2">
              <ProStatusDot tone={meta.dotTone} label="" />
              <ProChip tone={meta.chipTone}>{meta.label}</ProChip>
            </div>
          )
        },
      },
      {
        id: 'created_at',
        header: '创建时间',
        sortable: true,
        sortField: 'created_at',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap text-xs text-muted tabular-nums',
        cell: (file) => formatDateTime(file.created_at),
      },
      {
        id: 'purge_after',
        header: '计划清理时间',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap text-xs text-muted tabular-nums',
        cell: (file) => formatDateTime(file.purge_after, { emptyText: EMPTY_DISPLAY }),
      },
    ],
    [],
  )

  const filterSignature = `${search.category ?? ''}|${search.status ?? ''}|${search.keyword ?? ''}|${search.created_from ?? ''}|${search.created_to ?? ''}`

  return (
    <div className="flex flex-col gap-3">
      <Card
        role="region"
        aria-label="存储空间用量"
        data-testid="storage-usage-card"
        className="rounded-lg border border-separator bg-surface p-4"
      >
        {usageQuery.isPending ? (
          <div className="flex items-center gap-2.5 py-2 text-xs text-muted">
            <Spinner size="sm" />
            <span>正在加载存储用量统计…</span>
          </div>
        ) : usageQuery.isError ? (
          <Alert status="danger">
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Title>加载存储用量失败，请点击表格刷新重试</Alert.Title>
            </Alert.Content>
          </Alert>
        ) : usageData ? (
          <div className="flex flex-col gap-3.5">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                <span
                  aria-hidden="true"
                  className="flex size-7 items-center justify-center rounded-md bg-accent-soft text-accent-soft-foreground"
                >
                  <HardDrive className="size-4" />
                </span>
                <div>
                  <h2 className="text-sm font-semibold text-foreground">存储空间配额用量</h2>
                  <p className="text-xs text-muted tabular-nums">
                    当前未清理文件 {formatNumber(usageData.file_count)} 个
                    {usageData.calibrated_at ? ` · 最近校准：${formatDateTime(usageData.calibrated_at)}` : ''}
                  </p>
                </div>
              </div>

              <div className="text-right tabular-nums">
                <span data-testid="storage-used-bytes" className="text-base font-semibold text-foreground">
                  {formatBytes(usageData.used_bytes)}
                </span>
                <span className="mx-1 text-xs text-muted">/</span>
                <span data-testid="storage-quota-bytes" className="text-sm text-muted">
                  {formatBytes(usageData.quota_bytes)}
                </span>
              </div>
            </div>

            <Meter
              aria-label="存储空间配额占比"
              color={resolveMeterColor(usageRatio)}
              size="md"
              value={usagePercentValue}
              valueLabel={formatPercent(usageRatio)}
              className="w-full"
            >
              <div className="flex items-center justify-between text-xs">
                <Label className="text-xs text-muted">套餐存储配额使用率</Label>
                <Meter.Output className="font-medium text-foreground tabular-nums" />
              </div>
              <Meter.Track className="rounded-xs">
                <Meter.Fill className="rounded-xs" />
              </Meter.Track>
            </Meter>

            {categories.length > 0 ? (
              <div className="grid grid-cols-2 gap-2 sm:grid-cols-3 lg:grid-cols-5">
                {categories.map((cat) => (
                  <div
                    key={cat.category}
                    className="flex flex-col gap-0.5 rounded-md border border-separator bg-surface-secondary px-3 py-2"
                  >
                    <span className="text-xs text-muted">{FILE_CATEGORY_LABELS[cat.category]}</span>
                    <span className="text-sm font-semibold text-foreground tabular-nums">{formatBytes(cat.bytes)}</span>
                    <span className="text-[11px] text-muted tabular-nums">{formatNumber(cat.count)} 个文件</span>
                  </div>
                ))}
              </div>
            ) : null}
          </div>
        ) : null}
      </Card>

      <FilesFilterBar
        key={filterSignature}
        search={search}
        isSubmitting={filesQuery.isFetching}
        onValidationError={(message) => {
          setValidationError(message)
        }}
        onApply={(next) => {
          setValidationError(null)
          onSearchChange(next)
        }}
        onReset={() => {
          setValidationError(null)
          onSearchChange({
            page: FILES_DEFAULT_PAGE,
            page_size: search.page_size,
            ...(search.sort ? { sort: search.sort } : {}),
          })
        }}
      />

      {validationError !== null ? (
        <div role="alert">
          <Alert status="danger">
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Title>{validationError}</Alert.Title>
            </Alert.Content>
            <CloseButton
              aria-label="关闭筛选校验提示"
              onPress={() => {
                setValidationError(null)
              }}
            />
          </Alert>
        </div>
      ) : null}

      <ProTable
        title="文件管理"
        description="只读查看本单位文件元数据与存储配额占用情况（不提供下载他人文件能力）"
        ariaLabel="租户文件清单"
        minTableWidthClassName="min-w-[860px]"
        columns={columns}
        data={items}
        getRowId={(file) => file.file_id}
        totalLabel={(count) => `共 ${formatNumber(count)} 个文件`}
        isLoading={filesQuery.isPending}
        loadingText="正在加载文件清单…"
        isFetching={filesQuery.isFetching}
        errorMessage={filesQuery.isError ? '加载文件清单失败，请重试' : null}
        onRefresh={() => {
          void usageQuery.refetch()
          void filesQuery.refetch()
        }}
        sort={fileSortToProTableSort(search.sort)}
        onSortChange={(nextSort) => {
          const mapped = proTableSortToFileSort(nextSort)
          const nextSearch: FilesSearchParams = {
            ...search,
            page: FILES_DEFAULT_PAGE,
          }
          if (mapped) {
            nextSearch.sort = mapped
          } else {
            delete nextSearch.sort
          }
          onSearchChange(nextSearch)
        }}
        pagination={{
          page: search.page,
          pageSize: effectivePageSize,
          total,
          pageSizeOptions: FILES_PAGE_SIZE_OPTIONS,
          onChange: (next) => {
            onSearchChange({
              ...search,
              page: next.page,
              page_size: next.page_size,
            })
          },
        }}
        emptyState={
          <div className="flex flex-col items-center justify-center gap-2 text-center">
            <FolderOpen className="size-8 text-muted" aria-hidden="true" />
            <p className="text-sm font-medium text-foreground">暂无文件记录</p>
            <p className="text-xs text-muted">当前筛选条件下没有匹配的文件元数据记录。</p>
          </div>
        }
      />
    </div>
  )
}
