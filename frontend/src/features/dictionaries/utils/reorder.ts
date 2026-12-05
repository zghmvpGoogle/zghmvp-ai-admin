import type { DictionaryItemResponse } from '@/api/generated/model'

export function computeReorderedItems(
  items: readonly DictionaryItemResponse[],
  draggedIds: ReadonlySet<string>,
  targetId: string,
  dropPosition: 'before' | 'after' | 'on',
): DictionaryItemResponse[] {
  if (draggedIds.size === 0 || draggedIds.has(targetId)) {
    return [...items]
  }
  const moving = items.filter((item) => draggedIds.has(item.item_id))
  if (moving.length === 0) {
    return [...items]
  }
  const remaining = items.filter((item) => !draggedIds.has(item.item_id))
  const targetIndex = remaining.findIndex((item) => item.item_id === targetId)
  if (targetIndex < 0) {
    return [...items]
  }
  const insertIndex = dropPosition === 'before' ? targetIndex : targetIndex + 1
  return [...remaining.slice(0, insertIndex), ...moving, ...remaining.slice(insertIndex)]
}
