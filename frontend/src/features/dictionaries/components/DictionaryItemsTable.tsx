import { GripVertical } from 'lucide-react'
import { useRef } from 'react'
import {
  Button as AriaButton,
  Cell,
  Column,
  DropIndicator,
  Row,
  Table,
  TableBody,
  TableHeader,
  useDragAndDrop,
} from 'react-aria-components'

import { DictionaryStatus, type DictionaryItemResponse } from '@/api/generated/model'
import { ProChip, ProRowActions, ProStatusDot } from '@/components/common/ProChip'
import { useTableScrollPing } from '@/components/common/useTableScrollPing'
import { DICTIONARY_STATUS_LABELS } from '@/features/dictionaries/constants'
import { computeReorderedItems } from '@/features/dictionaries/utils/reorder'
import { EMPTY_DISPLAY } from '@/lib/format'

export interface DictionaryItemsTableProps {
  items: readonly DictionaryItemResponse[]
  isBuiltin: boolean
  canUpdateItem: boolean
  isReordering: boolean
  busyItemId: string | null
  onReorder: (nextItems: DictionaryItemResponse[]) => void
  onEditItem: (item: DictionaryItemResponse) => void
  onToggleItemStatus: (item: DictionaryItemResponse) => void
  onDeleteItem: (item: DictionaryItemResponse) => void
}

export function DictionaryItemsTable({
  items,
  isBuiltin,
  canUpdateItem,
  isReordering,
  busyItemId,
  onReorder,
  onEditItem,
  onToggleItemStatus,
  onDeleteItem,
}: DictionaryItemsTableProps) {
  const scrollContainerRef = useRef<HTMLDivElement>(null)
  const canMutate = !isBuiltin && canUpdateItem
  const enableDnd = canMutate && items.length > 1
  const canDrag = enableDnd && !isReordering
  const { pingLeft, pingRight } = useTableScrollPing(scrollContainerRef, `${String(items.length)}|${String(canMutate)}`)

  const { dragAndDropHooks } = useDragAndDrop<DictionaryItemResponse>({
    isDisabled: !canDrag,
    getItems: (keys) => {
      const result: Array<Record<string, string>> = []
      for (const key of keys) {
        const keyStr = String(key)
        const found = items.find((item) => item.item_id === keyStr)
        if (found) {
          result.push({
            'text/plain': `${found.label} (${found.value})`,
            'application/x-dictionary-item-id': found.item_id,
          })
        }
      }
      return result
    },
    onReorder: (event) => {
      if (!canDrag) {
        return
      }
      const draggedIds = new Set<string>()
      for (const key of event.keys) {
        draggedIds.add(String(key))
      }
      const targetId = String(event.target.key)
      const dropPos = event.target.dropPosition === 'before' ? 'before' : 'after'
      const nextItems = computeReorderedItems(items, draggedIds, targetId, dropPos)
      const changed = nextItems.some((item, idx) => item.item_id !== items[idx]?.item_id)
      if (changed) {
        onReorder(nextItems)
      }
    },
    renderDropIndicator: (target) => (
      <DropIndicator
        target={target}
        className="data-[drop-target]:h-0.5 data-[drop-target]:bg-accent data-[drop-target]:outline-2 data-[drop-target]:outline-accent"
      />
    ),
  })

  if (items.length === 0) {
    return (
      <div className="flex flex-col items-center justify-center gap-1.5 px-4 py-12 text-center">
        <p className="text-sm font-medium text-foreground">暂无字典项</p>
        <p className="text-xs text-muted">
          {isBuiltin ? '当前内置字典没有条目。' : '点击右上角「新增字典项」添加该类型的枚举项。'}
        </p>
      </div>
    )
  }

  return (
    <div
      ref={scrollContainerRef}
      data-table-scroll="true"
      data-ping-left={pingLeft ? 'true' : 'false'}
      data-ping-right={pingRight ? 'true' : 'false'}
      className="relative overflow-x-auto"
    >
      <Table
        key={enableDnd ? 'draggable' : 'static'}
        aria-label="字典项列表"
        dragAndDropHooks={enableDnd ? dragAndDropHooks : undefined}
        className="w-full min-w-[640px] border-separate border-spacing-0 text-left text-[13px]"
      >
        <TableHeader className="bg-surface-secondary text-foreground">
          {canMutate ? (
            <Column
              id="drag"
              aria-label="排序"
              className="w-10 border-b border-separator bg-surface-secondary px-2 py-2.5 text-center font-semibold whitespace-nowrap"
            >
              排序
            </Column>
          ) : null}
          <Column
            id="value"
            isRowHeader
            className="border-b border-separator bg-surface-secondary px-3 py-2.5 font-semibold whitespace-nowrap"
          >
            值
          </Column>
          <Column
            id="label"
            className="border-b border-separator bg-surface-secondary px-3 py-2.5 font-semibold whitespace-nowrap"
          >
            显示名称
          </Column>
          <Column
            id="status"
            className="border-b border-separator bg-surface-secondary px-3 py-2.5 font-semibold whitespace-nowrap"
          >
            状态
          </Column>
          <Column
            id="remark"
            className="border-b border-separator bg-surface-secondary px-3 py-2.5 font-semibold whitespace-nowrap"
          >
            备注
          </Column>
          {canMutate ? (
            <Column
              id="actions"
              data-sticky-edge="right"
              className="sticky right-0 z-20 w-px min-w-[88px] border-b border-separator bg-surface-secondary bg-clip-padding px-4 py-2.5 font-semibold whitespace-nowrap"
            >
              操作
            </Column>
          ) : null}
        </TableHeader>

        <TableBody items={items}>
          {(item) => {
            const isDisabled = item.status === DictionaryStatus.disabled
            const isRowBusy = busyItemId === item.item_id || isReordering
            const stickyActionBgClass = isDisabled
              ? 'bg-surface-tertiary group-data-[drop-target]/tr:bg-accent-soft'
              : 'bg-surface group-hover/tr:bg-surface-secondary group-data-[drop-target]/tr:bg-accent-soft'
            return (
              <Row
                id={item.item_id}
                key={item.item_id}
                textValue={`${item.label} ${item.value}`}
                data-testid={`dictionary-item-row-${item.value}`}
                data-item-id={item.item_id}
                className={`group/tr transition-colors data-[dragging]:opacity-50 data-[drop-target]:bg-accent-soft motion-reduce:transition-none ${
                  isDisabled ? 'bg-surface-tertiary text-muted' : 'bg-surface hover:bg-surface-secondary'
                }`}
              >
                {canMutate ? (
                  <Cell className="w-10 border-b border-separator px-2 py-2.5 text-center align-middle whitespace-nowrap group-last/tr:border-b-0">
                    <AriaButton
                      slot="drag"
                      aria-label={`拖拽排序：${item.label}`}
                      data-testid={`drag-handle-${item.value}`}
                      isDisabled={!canDrag}
                      className="inline-flex size-7 cursor-grab items-center justify-center rounded-sm text-muted hover:bg-default hover:text-foreground focus-visible:outline-2 focus-visible:outline-accent active:cursor-grabbing disabled:cursor-not-allowed disabled:opacity-40"
                    >
                      <GripVertical className="size-4" aria-hidden="true" />
                    </AriaButton>
                  </Cell>
                ) : null}

                <Cell className="border-b border-separator px-3 py-2.5 align-middle font-mono font-medium whitespace-nowrap text-foreground group-last/tr:border-b-0">
                  <span className={isDisabled ? 'text-muted' : 'text-foreground'}>{item.value}</span>
                </Cell>

                <Cell className="border-b border-separator px-3 py-2.5 align-middle whitespace-nowrap group-last/tr:border-b-0">
                  <div className="inline-flex flex-nowrap items-center gap-2 whitespace-nowrap">
                    <ProChip tone={item.color}>{item.label}</ProChip>
                    {item.builtin ? <ProChip tone="accent">内置</ProChip> : null}
                  </div>
                </Cell>

                <Cell className="border-b border-separator px-3 py-2.5 align-middle whitespace-nowrap group-last/tr:border-b-0">
                  <ProStatusDot
                    tone={item.status === DictionaryStatus.enabled ? 'success' : 'muted'}
                    label={DICTIONARY_STATUS_LABELS[item.status]}
                  />
                </Cell>

                <Cell className="max-w-[260px] min-w-[160px] border-b border-separator px-3 py-2.5 align-middle text-xs text-muted group-last/tr:border-b-0">
                  {item.remark ? (
                    <span className="block truncate" title={item.remark}>
                      {item.remark}
                    </span>
                  ) : (
                    EMPTY_DISPLAY
                  )}
                </Cell>

                {canMutate ? (
                  <Cell
                    data-sticky-edge="right"
                    className={`sticky right-0 z-10 w-px min-w-[88px] border-b border-separator bg-clip-padding px-4 py-2.5 align-middle whitespace-nowrap transition-colors group-last/tr:border-b-0 motion-reduce:transition-none ${stickyActionBgClass}`}
                  >
                    <ProRowActions
                      items={[
                        {
                          key: 'edit',
                          label: '编辑',
                          disabled: isRowBusy,
                          onPress: () => {
                            onEditItem(item)
                          },
                        },
                        {
                          key: 'toggle',
                          label: item.status === DictionaryStatus.enabled ? '停用' : '启用',
                          disabled: isRowBusy,
                          onPress: () => {
                            onToggleItemStatus(item)
                          },
                        },
                        {
                          key: 'delete',
                          label: '删除',
                          tone: 'danger',
                          disabled: isRowBusy,
                          onPress: () => {
                            onDeleteItem(item)
                          },
                        },
                      ]}
                    />
                  </Cell>
                ) : null}
              </Row>
            )
          }}
        </TableBody>
      </Table>
    </div>
  )
}
