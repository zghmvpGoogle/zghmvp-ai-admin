import { DictionaryItemColor, DictionaryStatus } from '@/api/generated/model'
import type { ProChipColor } from '@/components/common/ProChip'

export const DICTIONARY_PERMISSIONS = {
  typeRead: 'dictionary:type:read',
  typeCreate: 'dictionary:type:create',
  typeUpdate: 'dictionary:type:update',
  typeDelete: 'dictionary:type:delete',
  itemUpdate: 'dictionary:item:update',
} as const

export const DICTIONARY_PAGE_SIZE_OPTIONS = [10, 20, 50] as const

export const DICTIONARY_STATUS_LABELS: Readonly<Record<DictionaryStatus, string>> = {
  [DictionaryStatus.enabled]: '启用',
  [DictionaryStatus.disabled]: '停用',
}

export const DICTIONARY_COLOR_OPTIONS: ReadonlyArray<{
  value: DictionaryItemColor
  label: string
  chipTone: ProChipColor
}> = [
  { value: DictionaryItemColor.default, label: '默认中性', chipTone: 'default' },
  { value: DictionaryItemColor.accent, label: '极客蓝', chipTone: 'accent' },
  { value: DictionaryItemColor.success, label: '成功绿', chipTone: 'success' },
  { value: DictionaryItemColor.warning, label: '警告黄', chipTone: 'warning' },
  { value: DictionaryItemColor.danger, label: '危险红', chipTone: 'danger' },
]
