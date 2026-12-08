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

export const DICTIONARY_FIELD_ERROR_MESSAGES: Readonly<Record<string, string>> = {
  code_taken: '该字典类型编码已存在',
  name_taken: '该字典类型名称已存在',
  value_taken: '同一字典类型下已存在相同字典项值',
  label_taken: '同一字典类型下已存在相同显示名称',
  builtin_readonly: '系统内置字典对象不可修改或删除',
  item_limit_exceeded: '单个字典类型最多支持 500 个字典项',
  item_set_mismatch: '字典项列表已变化，请刷新后重新排序',
}
