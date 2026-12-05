import { Alert, AlertDialog, Button, Card, CloseButton, Input, ListBox, Select, Spinner } from '@heroui/react'
import { useQueryClient } from '@tanstack/react-query'
import { BookOpen, Lock, Pencil, Plus, Power, Trash2 } from 'lucide-react'
import { useMemo, useState } from 'react'
import { useStore } from 'zustand'

import {
  DictionaryStatus,
  ErrorCode,
  type DictionaryItemResponse,
  type DictionaryTypeSummary,
} from '@/api/generated/model'
import {
  Can,
  hasPermission,
  ProChip,
  ProStatusDot,
  ProTable,
  QueryFilter,
  type ProTableColumn,
  type QueryFilterItem,
} from '@/components/common'
import {
  DictionaryItemDrawer,
  type DictionaryItemDrawerTarget,
} from '@/features/dictionaries/components/DictionaryItemDrawer'
import { DictionaryItemsTable } from '@/features/dictionaries/components/DictionaryItemsTable'
import {
  DictionaryTypeDrawer,
  type DictionaryTypeDrawerTarget,
} from '@/features/dictionaries/components/DictionaryTypeDrawer'
import {
  DICTIONARY_PAGE_SIZE_OPTIONS,
  DICTIONARY_PERMISSIONS,
  DICTIONARY_STATUS_LABELS,
} from '@/features/dictionaries/constants'
import {
  getGetDictionaryTypeQueryKey,
  getListDictionaryTypesQueryKey,
  useDeleteDictionaryItemMutation,
  useDeleteDictionaryTypeMutation,
  useDictionaryTypeDetailQuery,
  useDictionaryTypesQuery,
  useReorderDictionaryItemsMutation,
  useUpdateDictionaryItemMutation,
  useUpdateDictionaryTypeStatusMutation,
} from '@/features/dictionaries/hooks'
import type { DictionariesSearchParams } from '@/features/dictionaries/utils/search-params'
import { ApiError, isStaleSessionResponseError } from '@/lib/api-client'
import { EMPTY_DISPLAY, formatDateTime, formatNumber } from '@/lib/format'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface DictionariesPageProps {
  search: DictionariesSearchParams
  sessionManager?: SessionManager
  onSearchChange: (next: DictionariesSearchParams) => void
}

const ALL_STATUS_KEY = '__all__'

function extractReferencedItemCount(detail: Record<string, unknown> | null | undefined): number | null {
  if (!detail || typeof detail !== 'object') {
    return null
  }
  const refs = detail.references
  if (refs && typeof refs === 'object' && 'items' in refs) {
    const raw = (refs as Record<string, unknown>).items
    if (typeof raw === 'number' && Number.isFinite(raw)) {
      return raw
    }
  }
  return null
}

export function DictionariesPage({
  search,
  sessionManager = defaultSessionManager,
  onSearchChange,
}: DictionariesPageProps) {
  const queryClient = useQueryClient()
  const permissions = useStore(sessionManager.store, (state) => state.session?.permissions)

  const canUpdateType = hasPermission(permissions, DICTIONARY_PERMISSIONS.typeUpdate)
  const canUpdateItem = hasPermission(permissions, DICTIONARY_PERMISSIONS.itemUpdate)

  const [filterKeyword, setFilterKeyword] = useState(search.keyword ?? '')
  const [filterStatus, setFilterStatus] = useState<string>(search.status ?? ALL_STATUS_KEY)
  const [selectedTypeId, setSelectedTypeId] = useState<string | null>(null)
  const [optimisticItemsByType, setOptimisticItemsByType] = useState<{
    typeId: string
    items: DictionaryItemResponse[]
  } | null>(null)

  const [typeDrawerTarget, setTypeDrawerTarget] = useState<DictionaryTypeDrawerTarget | null>(null)
  const [itemDrawerTarget, setItemDrawerTarget] = useState<DictionaryItemDrawerTarget | null>(null)
  const [deleteTypeTarget, setDeleteTypeTarget] = useState<DictionaryTypeSummary | null>(null)
  const [deleteItemTarget, setDeleteItemTarget] = useState<DictionaryItemResponse | null>(null)
  const [busyItemId, setBusyItemId] = useState<string | null>(null)
  const [feedback, setFeedback] = useState<{ status: 'success' | 'danger'; message: string } | null>(null)

  const listQuery = useDictionaryTypesQuery(
    {
      page: search.page,
      page_size: search.page_size,
      ...(search.keyword ? { keyword: search.keyword } : {}),
      ...(search.status ? { status: search.status } : {}),
    },
    sessionManager,
  )

  const listData = listQuery.data?.status === 200 ? listQuery.data.data : null
  const types = useMemo<DictionaryTypeSummary[]>(() => listData?.items ?? [], [listData])
  const total = listData?.total ?? 0
  const effectivePageSize = listData?.page_size ?? search.page_size

  const activeTypeId = useMemo(() => {
    if (selectedTypeId !== null && types.some((t) => t.type_id === selectedTypeId)) {
      return selectedTypeId
    }
    return types[0]?.type_id ?? null
  }, [selectedTypeId, types])

  const detailQuery = useDictionaryTypeDetailQuery(activeTypeId, sessionManager)
  const typeDetail = detailQuery.data?.status === 200 ? detailQuery.data.data : null

  const updateTypeStatusMutation = useUpdateDictionaryTypeStatusMutation(sessionManager)
  const deleteTypeMutation = useDeleteDictionaryTypeMutation(sessionManager)
  const updateItemMutation = useUpdateDictionaryItemMutation(sessionManager)
  const deleteItemMutation = useDeleteDictionaryItemMutation(sessionManager)
  const reorderItemsMutation = useReorderDictionaryItemsMutation(sessionManager)

  const displayedItems: readonly DictionaryItemResponse[] =
    typeDetail !== null && optimisticItemsByType !== null && optimisticItemsByType.typeId === typeDetail.type_id
      ? optimisticItemsByType.items
      : (typeDetail?.items ?? [])

  const refreshDictionaries = async (typeId?: string | null) => {
    await queryClient.invalidateQueries({ queryKey: getListDictionaryTypesQueryKey() })
    if (typeId) {
      await queryClient.invalidateQueries({ queryKey: getGetDictionaryTypeQueryKey(typeId) })
    }
  }

  const handleToggleTypeStatus = async () => {
    if (typeDetail === null || typeDetail.builtin || !canUpdateType) {
      return
    }
    setFeedback(null)
    const nextStatus =
      typeDetail.status === DictionaryStatus.enabled ? DictionaryStatus.disabled : DictionaryStatus.enabled
    try {
      await updateTypeStatusMutation.mutateAsync({
        typeId: typeDetail.type_id,
        data: { status: nextStatus, version: typeDetail.version },
      })
      setFeedback({
        status: 'success',
        message: `已${DICTIONARY_STATUS_LABELS[nextStatus]}字典类型「${typeDetail.name}」`,
      })
      await refreshDictionaries(typeDetail.type_id)
    } catch (error) {
      if (isStaleSessionResponseError(error)) {
        return
      }
      if (error instanceof ApiError && error.code === ErrorCode.OBJECT_VERSION_CONFLICT) {
        setFeedback({ status: 'danger', message: '该字典类型已被他人修改，已刷新最新数据，请重试' })
        await refreshDictionaries(typeDetail.type_id)
        return
      }
      setFeedback({
        status: 'danger',
        message: error instanceof ApiError ? error.response.message || '切换类型状态失败' : '网络异常，切换状态失败',
      })
    }
  }

  const handleConfirmDeleteType = async () => {
    if (deleteTypeTarget === null) {
      return
    }
    setFeedback(null)
    try {
      await deleteTypeMutation.mutateAsync({ typeId: deleteTypeTarget.type_id })
      const deletedName = deleteTypeTarget.name
      const deletedId = deleteTypeTarget.type_id
      setDeleteTypeTarget(null)
      if (selectedTypeId === deletedId) {
        setSelectedTypeId(null)
      }
      setFeedback({ status: 'success', message: `已删除字典类型「${deletedName}」` })
      await refreshDictionaries()
    } catch (error) {
      if (isStaleSessionResponseError(error)) {
        return
      }
      setDeleteTypeTarget(null)
      if (error instanceof ApiError && error.code === ErrorCode.OBJECT_IN_USE) {
        const count = extractReferencedItemCount(error.detail)
        setFeedback({
          status: 'danger',
          message:
            count !== null
              ? `该字典类型下仍有 ${formatNumber(count)} 个字典项，请先删除全部字典项后再删除类型`
              : error.response.message || '该字典类型下仍有字典项，无法直接删除',
        })
        await refreshDictionaries(deleteTypeTarget.type_id)
        return
      }
      setFeedback({
        status: 'danger',
        message: error instanceof ApiError ? error.response.message || '删除字典类型失败' : '网络异常，删除失败',
      })
    }
  }

  const handleToggleItemStatus = async (item: DictionaryItemResponse) => {
    if (typeDetail === null || typeDetail.builtin || item.builtin || !canUpdateItem) {
      return
    }
    setFeedback(null)
    setBusyItemId(item.item_id)
    const nextStatus = item.status === DictionaryStatus.enabled ? DictionaryStatus.disabled : DictionaryStatus.enabled
    try {
      await updateItemMutation.mutateAsync({
        itemId: item.item_id,
        data: {
          label: item.label,
          color: item.color,
          remark: item.remark ?? null,
          status: nextStatus,
          version: item.version,
        },
      })
      setFeedback({
        status: 'success',
        message: `已${DICTIONARY_STATUS_LABELS[nextStatus]}字典项「${item.label}」`,
      })
      await refreshDictionaries(typeDetail.type_id)
    } catch (error) {
      if (isStaleSessionResponseError(error)) {
        return
      }
      if (error instanceof ApiError && error.code === ErrorCode.OBJECT_VERSION_CONFLICT) {
        setFeedback({ status: 'danger', message: '该字典项已被他人修改，已刷新最新数据，请重试' })
        await refreshDictionaries(typeDetail.type_id)
        return
      }
      setFeedback({
        status: 'danger',
        message: error instanceof ApiError ? error.response.message || '更新字典项状态失败' : '网络异常，更新失败',
      })
    } finally {
      setBusyItemId(null)
    }
  }

  const handleConfirmDeleteItem = async () => {
    if (deleteItemTarget === null || typeDetail === null) {
      return
    }
    setFeedback(null)
    setBusyItemId(deleteItemTarget.item_id)
    try {
      await deleteItemMutation.mutateAsync({ itemId: deleteItemTarget.item_id })
      const deletedLabel = deleteItemTarget.label
      setDeleteItemTarget(null)
      setFeedback({ status: 'success', message: `已删除字典项「${deletedLabel}」` })
      await refreshDictionaries(typeDetail.type_id)
    } catch (error) {
      if (isStaleSessionResponseError(error)) {
        return
      }
      setDeleteItemTarget(null)
      setFeedback({
        status: 'danger',
        message: error instanceof ApiError ? error.response.message || '删除字典项失败' : '网络异常，删除失败',
      })
    } finally {
      setBusyItemId(null)
    }
  }

  const handleReorderItems = async (nextItems: DictionaryItemResponse[]) => {
    if (typeDetail === null || typeDetail.builtin || !canUpdateItem) {
      return
    }
    setFeedback(null)
    setOptimisticItemsByType({ typeId: typeDetail.type_id, items: nextItems })

    try {
      await reorderItemsMutation.mutateAsync({
        typeId: typeDetail.type_id,
        data: {
          item_ids: nextItems.map((item) => item.item_id),
          type_version: typeDetail.version,
        },
      })
      setOptimisticItemsByType(null)
      setFeedback({ status: 'success', message: '字典项顺序已更新' })
      await refreshDictionaries(typeDetail.type_id)
    } catch (error) {
      setOptimisticItemsByType(null)
      if (isStaleSessionResponseError(error)) {
        return
      }
      if (error instanceof ApiError && error.code === ErrorCode.OBJECT_VERSION_CONFLICT) {
        setFeedback({ status: 'danger', message: '字典项排序发生版本冲突，已恢复原顺序并刷新，请重试' })
        await refreshDictionaries(typeDetail.type_id)
        return
      }
      setFeedback({
        status: 'danger',
        message:
          error instanceof ApiError
            ? `${error.response.message || '保存排序失败'}，已恢复原顺序`
            : '网络异常，保存排序失败，已恢复原顺序',
      })
    }
  }

  const filterItems = useMemo<readonly QueryFilterItem[]>(
    () => [
      {
        key: 'keyword',
        label: '关键字',
        htmlFor: 'dict-filter-keyword',
        content: (
          <Input
            id="dict-filter-keyword"
            fullWidth
            placeholder="输入编码或名称"
            value={filterKeyword}
            onChange={(event) => {
              setFilterKeyword(event.target.value)
            }}
          />
        ),
      },
      {
        key: 'status',
        label: '状态',
        content: (
          <Select
            aria-label="按状态筛选字典类型"
            value={filterStatus}
            onChange={(selected) => {
              if (typeof selected === 'string') {
                setFilterStatus(selected)
              }
            }}
          >
            <Select.Trigger>
              <Select.Value />
              <Select.Indicator />
            </Select.Trigger>
            <Select.Popover>
              <ListBox>
                <ListBox.Item id={ALL_STATUS_KEY} textValue="全部状态">
                  全部状态
                  <ListBox.ItemIndicator />
                </ListBox.Item>
                <ListBox.Item id={DictionaryStatus.enabled} textValue="启用">
                  启用
                  <ListBox.ItemIndicator />
                </ListBox.Item>
                <ListBox.Item id={DictionaryStatus.disabled} textValue="停用">
                  停用
                  <ListBox.ItemIndicator />
                </ListBox.Item>
              </ListBox>
            </Select.Popover>
          </Select>
        ),
      },
    ],
    [filterKeyword, filterStatus],
  )

  const typeColumns = useMemo<readonly ProTableColumn<DictionaryTypeSummary>[]>(
    () => [
      {
        id: 'name',
        header: '名称 / 编码',
        isRowHeader: true,
        cell: (row) => (
          <div className="flex flex-col gap-0.5">
            <div className="flex flex-wrap items-center gap-1.5">
              <span
                className={`font-medium ${row.status === DictionaryStatus.disabled ? 'text-muted' : 'text-foreground'}`}
              >
                {row.name}
              </span>
              {row.builtin ? <ProChip tone="accent">内置</ProChip> : null}
            </div>
            <span className="font-mono text-xs text-muted">{row.code}</span>
          </div>
        ),
      },
      {
        id: 'status',
        header: '状态',
        cell: (row) => (
          <ProStatusDot
            tone={row.status === DictionaryStatus.enabled ? 'success' : 'muted'}
            label={DICTIONARY_STATUS_LABELS[row.status]}
          />
        ),
      },
      {
        id: 'item_count',
        header: '项数',
        cellClassName: 'tabular-nums',
        cell: (row) => formatNumber(row.item_count),
      },
      {
        id: 'updated_at',
        header: '更新时间',
        cellClassName: 'text-xs text-muted tabular-nums',
        cell: (row) => formatDateTime(row.updated_at),
      },
    ],
    [],
  )

  return (
    <div className="flex flex-col gap-3">
      {feedback !== null ? (
        <div role={feedback.status === 'danger' ? 'alert' : 'status'} data-testid="dictionaries-feedback">
          <Alert status={feedback.status}>
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Title>{feedback.message}</Alert.Title>
            </Alert.Content>
            <CloseButton
              aria-label="关闭数据字典提示"
              onPress={() => {
                setFeedback(null)
              }}
            />
          </Alert>
        </div>
      ) : null}

      <div className="grid grid-cols-1 gap-3 xl:grid-cols-12">
        <div className="flex min-w-0 flex-col gap-3 xl:col-span-5">
          <QueryFilter
            ariaLabel="字典类型筛选"
            items={filterItems}
            isSubmitting={listQuery.isFetching}
            onSearch={() => {
              const trimmed = filterKeyword.trim()
              const nextStatus =
                filterStatus === DictionaryStatus.enabled || filterStatus === DictionaryStatus.disabled
                  ? filterStatus
                  : undefined
              onSearchChange({
                page: 1,
                page_size: search.page_size,
                ...(trimmed.length > 0 ? { keyword: trimmed } : {}),
                ...(nextStatus !== undefined ? { status: nextStatus } : {}),
              })
            }}
            onReset={() => {
              setFilterKeyword('')
              setFilterStatus(ALL_STATUS_KEY)
              onSearchChange({ page: 1, page_size: search.page_size })
            }}
          />

          <ProTable
            title="数据字典类型"
            description="选中左侧类型即可在右侧维护该类型下的全部字典项"
            ariaLabel="字典类型列表"
            minTableWidthClassName="min-w-[420px]"
            columns={typeColumns}
            data={types}
            getRowId={(row) => row.type_id}
            activeRowId={activeTypeId}
            onRowClick={(row) => {
              setSelectedTypeId(row.type_id)
              setOptimisticItemsByType(null)
            }}
            total={total}
            totalLabel={(count) => `共 ${formatNumber(count)} 个类型`}
            isLoading={listQuery.isPending}
            loadingText="正在加载字典类型…"
            isFetching={listQuery.isFetching}
            errorMessage={listQuery.isError ? '加载字典类型失败，请重试' : null}
            onRefresh={() => {
              void listQuery.refetch()
            }}
            primaryActions={
              <Can permission={DICTIONARY_PERMISSIONS.typeCreate}>
                <Button
                  size="sm"
                  variant="primary"
                  onPress={() => {
                    setFeedback(null)
                    setTypeDrawerTarget({ mode: 'create' })
                  }}
                >
                  <Plus className="size-3.5" aria-hidden="true" />
                  新建类型
                </Button>
              </Can>
            }
            pagination={{
              page: search.page,
              pageSize: effectivePageSize,
              total,
              pageSizeOptions: DICTIONARY_PAGE_SIZE_OPTIONS,
              onChange: (next) => {
                onSearchChange({
                  ...search,
                  page: next.page,
                  page_size: next.page_size,
                })
              },
            }}
            emptyState={
              <div className="flex flex-col items-center justify-center gap-1.5 text-center">
                <BookOpen className="size-8 text-muted" aria-hidden="true" />
                <p className="text-sm font-medium text-foreground">暂无字典类型</p>
                <p className="text-xs text-muted">可调整筛选条件或新建自定义字典类型。</p>
              </div>
            }
          />
        </div>

        <div className="flex min-w-0 flex-col gap-3 xl:col-span-7">
          {activeTypeId === null ? (
            <Card className="flex flex-col items-center justify-center gap-2 rounded-lg border border-separator bg-surface py-16 text-center">
              <BookOpen className="size-8 text-muted" aria-hidden="true" />
              <p className="text-sm font-medium text-foreground">请选择左侧字典类型</p>
              <p className="text-xs text-muted">点击左侧列表中的任意字典类型即可查看并管理其字典项。</p>
            </Card>
          ) : detailQuery.isPending ? (
            <Card className="flex items-center justify-center gap-2 rounded-lg border border-separator bg-surface py-16">
              <Spinner size="sm" />
              <span className="text-sm text-muted">正在加载字典详情…</span>
            </Card>
          ) : detailQuery.isError || typeDetail === null ? (
            <Alert status="danger" role="alert">
              <Alert.Indicator />
              <Alert.Content>
                <Alert.Title>加载字典详情失败</Alert.Title>
                <Alert.Description>请刷新或重新选择字典类型。</Alert.Description>
              </Alert.Content>
            </Alert>
          ) : (
            <>
              <Card
                data-testid="dictionary-type-detail-header"
                className="rounded-lg border border-separator bg-surface p-0"
              >
                <Card.Content className="flex flex-col gap-2.5 px-4 py-3.5">
                  <div className="flex flex-wrap items-start justify-between gap-3">
                    <div className="flex min-w-0 flex-col gap-1">
                      <div className="flex flex-wrap items-center gap-2">
                        <h2 className="text-base font-semibold text-foreground">{typeDetail.name}</h2>
                        <code className="rounded-xs bg-surface-secondary px-1.5 py-0.5 font-mono text-xs text-muted">
                          {typeDetail.code}
                        </code>
                        <ProStatusDot
                          tone={typeDetail.status === DictionaryStatus.enabled ? 'success' : 'muted'}
                          label={DICTIONARY_STATUS_LABELS[typeDetail.status]}
                        />
                        {typeDetail.builtin ? (
                          <ProChip tone="accent">
                            <span className="inline-flex items-center gap-1">
                              <Lock className="size-3" aria-hidden="true" />
                              内置
                            </span>
                          </ProChip>
                        ) : null}
                      </div>
                      <p className="text-xs text-muted">{typeDetail.description || EMPTY_DISPLAY}</p>
                    </div>

                    {!typeDetail.builtin ? (
                      <div className="flex shrink-0 flex-wrap items-center gap-2">
                        <Can permission={DICTIONARY_PERMISSIONS.typeUpdate}>
                          <Button
                            size="sm"
                            variant="outline"
                            onPress={() => {
                              setFeedback(null)
                              setTypeDrawerTarget({ mode: 'edit', type: typeDetail })
                            }}
                          >
                            <Pencil className="size-3.5" aria-hidden="true" />
                            编辑类型
                          </Button>
                          <Button
                            size="sm"
                            variant="outline"
                            isPending={updateTypeStatusMutation.isPending}
                            onPress={() => {
                              void handleToggleTypeStatus()
                            }}
                          >
                            <Power className="size-3.5" aria-hidden="true" />
                            {typeDetail.status === DictionaryStatus.enabled ? '停用类型' : '启用类型'}
                          </Button>
                        </Can>

                        <Can permission={DICTIONARY_PERMISSIONS.typeDelete}>
                          <Button
                            size="sm"
                            variant="danger"
                            onPress={() => {
                              setFeedback(null)
                              setDeleteTypeTarget(typeDetail)
                            }}
                          >
                            <Trash2 className="size-3.5" aria-hidden="true" />
                            删除类型
                          </Button>
                        </Can>
                      </div>
                    ) : null}
                  </div>

                  {typeDetail.builtin ? (
                    <div
                      data-testid="dictionary-builtin-notice"
                      className="flex items-center gap-2 rounded-md border border-separator bg-surface-secondary px-3 py-2 text-xs text-muted"
                    >
                      <Lock className="size-3.5 shrink-0 text-accent" aria-hidden="true" />
                      <span>内置字典由系统代码统一维护，仅支持查看，不可新增、编辑、停用、删除或拖拽排序。</span>
                    </div>
                  ) : null}
                </Card.Content>
              </Card>

              <Card
                data-testid="dictionary-items-card"
                className="overflow-hidden rounded-lg border border-separator bg-surface p-0"
              >
                <Card.Header className="flex flex-row flex-wrap items-center justify-between gap-2 border-b border-separator px-4 py-3">
                  <div className="flex items-center gap-2">
                    <Card.Title className="text-sm font-semibold text-foreground">字典项</Card.Title>
                    <span className="text-xs text-muted tabular-nums">共 {formatNumber(displayedItems.length)} 项</span>
                    {!typeDetail.builtin && canUpdateItem && displayedItems.length > 1 ? (
                      <span className="text-xs text-muted">（拖动左侧手柄可调整顺序）</span>
                    ) : null}
                  </div>

                  {!typeDetail.builtin ? (
                    <Can permission={DICTIONARY_PERMISSIONS.itemUpdate}>
                      <Button
                        size="sm"
                        variant="primary"
                        onPress={() => {
                          setFeedback(null)
                          setItemDrawerTarget({ mode: 'create', typeDetail })
                        }}
                      >
                        <Plus className="size-3.5" aria-hidden="true" />
                        新增字典项
                      </Button>
                    </Can>
                  ) : null}
                </Card.Header>
                <Card.Content className="p-0">
                  <DictionaryItemsTable
                    items={displayedItems}
                    isBuiltin={typeDetail.builtin}
                    canUpdateItem={canUpdateItem}
                    isReordering={reorderItemsMutation.isPending}
                    busyItemId={busyItemId}
                    onReorder={(nextItems) => {
                      void handleReorderItems(nextItems)
                    }}
                    onEditItem={(item) => {
                      setFeedback(null)
                      setItemDrawerTarget({ mode: 'edit', typeDetail, item })
                    }}
                    onToggleItemStatus={(item) => {
                      void handleToggleItemStatus(item)
                    }}
                    onDeleteItem={(item) => {
                      setFeedback(null)
                      setDeleteItemTarget(item)
                    }}
                  />
                </Card.Content>
              </Card>
            </>
          )}
        </div>
      </div>

      <DictionaryTypeDrawer
        key={
          typeDrawerTarget === null
            ? 'dict-type-closed'
            : typeDrawerTarget.mode === 'create'
              ? 'dict-type-create'
              : `dict-type-edit:${typeDrawerTarget.type.type_id}:${String(typeDrawerTarget.type.version)}`
        }
        target={typeDrawerTarget}
        sessionManager={sessionManager}
        onClose={() => {
          setTypeDrawerTarget(null)
        }}
        onSaved={(mode, detail) => {
          setTypeDrawerTarget(null)
          setSelectedTypeId(detail.type_id)
          setFeedback({
            status: 'success',
            message: mode === 'create' ? `已新建字典类型「${detail.name}」` : `已更新字典类型「${detail.name}」`,
          })
          void refreshDictionaries(detail.type_id)
        }}
        onConflictRefresh={(message) => {
          setTypeDrawerTarget(null)
          setFeedback({ status: 'danger', message })
          void refreshDictionaries(activeTypeId)
        }}
      />

      <DictionaryItemDrawer
        key={
          itemDrawerTarget === null
            ? 'dict-item-closed'
            : itemDrawerTarget.mode === 'create'
              ? `dict-item-create:${itemDrawerTarget.typeDetail.type_id}:${String(itemDrawerTarget.typeDetail.version)}`
              : `dict-item-edit:${itemDrawerTarget.item.item_id}:${String(itemDrawerTarget.item.version)}`
        }
        target={itemDrawerTarget}
        sessionManager={sessionManager}
        onClose={() => {
          setItemDrawerTarget(null)
        }}
        onSaved={(mode, saved) => {
          setItemDrawerTarget(null)
          setFeedback({
            status: 'success',
            message: mode === 'create' ? `已新增字典项「${saved.label}」` : `已更新字典项「${saved.label}」`,
          })
          void refreshDictionaries(activeTypeId)
        }}
        onConflictRefresh={(message) => {
          setItemDrawerTarget(null)
          setFeedback({ status: 'danger', message })
          void refreshDictionaries(activeTypeId)
        }}
      />

      <AlertDialog.Backdrop
        isOpen={deleteTypeTarget !== null}
        isDismissable={!deleteTypeMutation.isPending}
        isKeyboardDismissDisabled={deleteTypeMutation.isPending}
        onOpenChange={(open) => {
          if (!open && !deleteTypeMutation.isPending) {
            setDeleteTypeTarget(null)
          }
        }}
      >
        <AlertDialog.Container>
          <AlertDialog.Dialog className="sm:max-w-[440px]">
            {deleteTypeTarget !== null ? (
              <>
                <AlertDialog.Header>
                  <AlertDialog.Icon status="danger" />
                  <AlertDialog.Heading>确认删除字典类型</AlertDialog.Heading>
                </AlertDialog.Header>
                <AlertDialog.Body>
                  <p className="text-sm leading-6 text-foreground">
                    确定要删除字典类型「{deleteTypeTarget.name}（{deleteTypeTarget.code}
                    ）」吗？仅空的字典类型允许删除，删除后不可恢复。
                  </p>
                </AlertDialog.Body>
                <AlertDialog.Footer>
                  <Button
                    variant="outline"
                    isDisabled={deleteTypeMutation.isPending}
                    onPress={() => {
                      setDeleteTypeTarget(null)
                    }}
                  >
                    取消
                  </Button>
                  <Button
                    variant="danger"
                    isPending={deleteTypeMutation.isPending}
                    onPress={() => {
                      void handleConfirmDeleteType()
                    }}
                  >
                    确认删除
                  </Button>
                </AlertDialog.Footer>
              </>
            ) : null}
          </AlertDialog.Dialog>
        </AlertDialog.Container>
      </AlertDialog.Backdrop>

      <AlertDialog.Backdrop
        isOpen={deleteItemTarget !== null}
        isDismissable={!deleteItemMutation.isPending}
        isKeyboardDismissDisabled={deleteItemMutation.isPending}
        onOpenChange={(open) => {
          if (!open && !deleteItemMutation.isPending) {
            setDeleteItemTarget(null)
          }
        }}
      >
        <AlertDialog.Container>
          <AlertDialog.Dialog className="sm:max-w-[440px]">
            {deleteItemTarget !== null ? (
              <>
                <AlertDialog.Header>
                  <AlertDialog.Icon status="danger" />
                  <AlertDialog.Heading>确认删除字典项</AlertDialog.Heading>
                </AlertDialog.Header>
                <AlertDialog.Body>
                  <p className="text-sm leading-6 text-foreground">
                    确定要删除字典项「{deleteItemTarget.label}（{deleteItemTarget.value}）」吗？删除后不可恢复。
                  </p>
                </AlertDialog.Body>
                <AlertDialog.Footer>
                  <Button
                    variant="outline"
                    isDisabled={deleteItemMutation.isPending}
                    onPress={() => {
                      setDeleteItemTarget(null)
                    }}
                  >
                    取消
                  </Button>
                  <Button
                    variant="danger"
                    isPending={deleteItemMutation.isPending}
                    onPress={() => {
                      void handleConfirmDeleteItem()
                    }}
                  >
                    确认删除
                  </Button>
                </AlertDialog.Footer>
              </>
            ) : null}
          </AlertDialog.Dialog>
        </AlertDialog.Container>
      </AlertDialog.Backdrop>
    </div>
  )
}
