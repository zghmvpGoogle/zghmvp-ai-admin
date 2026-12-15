import type { CanvasItem } from '@/api/generated/model'
import type { ProSelectOption } from '@/components/common/ProSelect'

const NODE_TYPE_LABELS: Readonly<Record<string, string>> = {
  dataset: '数据集',
  excel: '临时表格',
  filter: '筛选',
  split: '分流',
  join: '关联',
  union: '纵向合并',
  lookup: '映射查找',
  org_match: '组织匹配',
  aggregate: '分组汇总',
  ratio: '占比计算',
  select: '字段选择',
  sort: '排序',
  trim: '截断',
  convert: '类型转换',
  missing: '缺失值处理',
  unique: '唯一值',
  deduplicate: '去重',
  clean: '清洗',
  standardize: '规则标准化',
  window_stats: '窗口统计',
  subflow: '子流程',
  formula: '公式计算',
  sql: 'SQL 查询',
  python: 'Python 脚本',
  output: '输出节点',
  chart: '图表节点',
}

export const COMMON_PORT_OPTIONS: readonly ProSelectOption[] = [
  { value: 'output', label: 'output（默认输出）' },
  { value: 'matched', label: 'matched（匹配分支）' },
  { value: 'unmatched', label: 'unmatched（未匹配分支）' },
  { value: 'unique', label: 'unique（去重保留）' },
  { value: 'duplicates', label: 'duplicates（重复记录）' },
]

export function getCanvasNodeOptions(canvas: CanvasItem | undefined): ProSelectOption[] {
  if (!canvas) {
    return []
  }
  return canvas.definition.nodes.map((node) => {
    const typeLabel = NODE_TYPE_LABELS[node.type] ?? node.type
    const title = node.label?.trim() ? `${node.label.trim()}（${node.id}）` : node.id
    return {
      value: node.id,
      label: title,
      meta: typeLabel,
    }
  })
}

export function getDefaultCanvasNodeId(canvas: CanvasItem | undefined): string {
  if (!canvas || canvas.definition.nodes.length === 0) {
    return ''
  }
  const preferred = canvas.definition.nodes.find((node) => node.type === 'output' || node.type === 'chart')
  if (preferred) {
    return preferred.id
  }
  return canvas.definition.nodes[canvas.definition.nodes.length - 1]?.id ?? ''
}

export function getCanvasParameterOptions(canvas: CanvasItem | undefined): ProSelectOption[] {
  if (!canvas?.parameters?.length) {
    return []
  }
  return canvas.parameters.map((param) => ({
    value: param.name,
    label: param.name,
    meta: param.kind,
  }))
}

export function sanitizeIdentifier(raw: string, fallbackPrefix: string): string {
  const cleaned = raw
    .trim()
    .replace(/[^a-zA-Z0-9_-]+/g, '_')
    .replace(/^_+/, '')
    .slice(0, 64)
  return cleaned || `${fallbackPrefix}_${String(Date.now()).slice(-6)}`
}

export function isValidWidgetId(value: string): boolean {
  return /^[a-zA-Z0-9_-]{1,64}$/.test(value)
}

export function isValidIdentifier(value: string): boolean {
  return /^[a-z][a-z0-9_]{0,62}$/.test(value)
}

export function isValidFieldName(value: string): boolean {
  return /^[a-zA-Z\u4e00-\u9fff][a-zA-Z0-9_\u4e00-\u9fff]{0,62}$/.test(value)
}
