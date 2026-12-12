import { z } from 'zod'
import { createStore } from 'zustand'
import type { CanvasItem, DatasetItem, NodeResult, Parameter, Plan, Position } from '@/api/generated/model'
import { SaveAnalysisCanvasBody } from '@/api/generated/zod/analysis/analysis.zod'
import { formatNumber } from '@/lib/format'

export type Step = Plan['nodes'][number]
export type Kind = Step['type']
export type Display = 'table' | 'chart' | 'pivot'
export type Results = Record<string, NodeResult | undefined>
export const labels = {
  dataset: '读取数据集',
  filter: '筛选',
  aggregate: '分组汇总',
  post_calc: '计算比值',
  select_rename: '选列与改名',
  sort: '排序',
  output: '输出',
  sql: 'SQL',
  python: 'Python',
} satisfies Record<Kind, string>
export const modes = { table: '表格', chart: '图表', pivot: '透视表' }
export const parameterLabels = { month: '月份', department: '部门', dimension: '维度文本', number: '数值' }
export const keyPattern = /^[a-z][a-z0-9_]{0,62}$/
const position = z.object({ x: z.number().int(), y: z.number().int() })
export interface Draft {
  plan: Plan
  parameters: Parameter[]
  selected: string
}
export function draftOf(item?: CanvasItem): Draft {
  const plan = item?.definition ?? { schema_version: 1, nodes: [], edges: [] }
  return { plan, parameters: item?.parameters ?? [], selected: plan.nodes.at(-1)?.id ?? '' }
}
export function pathTo(plan: Plan, id: string): Step[] {
  const path: Step[] = []
  const seen = new Set<string>()
  let current: string | undefined = id
  while (current) {
    if (seen.has(current)) throw new Error('画布不允许循环连线')
    seen.add(current)
    const node = plan.nodes.find((n) => n.id === current)
    if (!node) throw new Error('找不到上游节点')
    path.unshift(node)
    current = plan.edges.find((e) => e.target === current)?.source
  }
  return path
}
export function canConnect(plan: Plan, source: string, target: string) {
  return (
    plan.nodes.some((n) => n.id === source) &&
    plan.nodes.some((n) => n.id === target && n.type !== 'dataset') &&
    !plan.edges.some((e) => e.source === source && e.target === target) &&
    !pathTo(plan, source).some((n) => n.id === target)
  )
}
export function reconnect(plan: Plan, source: string, target: string): Plan {
  if (!canConnect(plan, source, target)) throw new Error('连线重复或将形成环')
  return { ...plan, edges: [...plan.edges.filter((e) => e.target !== target), { source, target }] }
}
export function locate(plan: Plan, id: string): Position {
  const saved = plan.positions?.[id]
  if (saved) return position.parse(saved)
  const depth = pathTo(plan, id).length
  const lane = plan.nodes.filter((n) => pathTo(plan, n.id).length === depth).findIndex((n) => n.id === id)
  return { x: (depth - 1) * 266, y: lane * 124 }
}
export function updateNode(draft: Draft, node: Step, parameter?: Parameter): Draft {
  const { plan, selected } = draft
  const exists = plan.nodes.some((n) => n.id === node.id)
  const nodes = exists ? plan.nodes.map((n) => (n.id === node.id ? node : n)) : [...plan.nodes, node]
  const edges = exists || node.type === 'dataset' ? plan.edges : [...plan.edges, { source: selected, target: node.id }]
  const positions = { ...plan.positions }
  if (!exists) {
    const parent = selected ? locate(plan, selected) : null
    const point = parent ? { x: parent.x + 266, y: parent.y } : { x: 0, y: 0 }
    const occupied = plan.nodes.map((n) => locate(plan, n.id))
    while (occupied.some((p) => Math.abs(p.x - point.x) < 232 && Math.abs(p.y - point.y) < 102)) point.y += 124
    positions[node.id] = point
  }
  const parameters = draft.parameters.filter(
    (p) => p.name !== parameter?.name && nodes.some((n) => n.type === 'filter' && n.parameter === p.name),
  )
  if (parameter) parameters.push(parameter)
  return { selected: node.id, plan: { ...plan, nodes, edges, positions }, parameters }
}
export function removeBranch({ plan, selected, parameters }: Draft): Draft {
  const nodes = plan.nodes.filter((n) => !pathTo(plan, n.id).some((p) => p.id === selected))
  const ids = new Set(nodes.map((n) => n.id))
  return {
    selected: plan.edges.find((e) => e.target === selected)?.source ?? '',
    parameters: parameters.filter((p) => nodes.some((n) => n.type === 'filter' && n.parameter === p.name)),
    plan: {
      ...plan,
      nodes,
      edges: plan.edges.filter((e) => ids.has(e.target)),
      positions: Object.fromEntries(Object.entries(plan.positions ?? {}).filter(([id]) => ids.has(id))),
    },
  }
}
export function validateDraft({ plan, parameters }: Draft) {
  if (!SaveAnalysisCanvasBody.safeParse({ name: '校验', definition: plan, parameters }).success)
    return '请检查必填项、代码长度与字段名。名称须以小写字母开头，仅含小写字母、数字和下划线，最多 63 位。'
  const roots = plan.nodes.filter((n) => n.type === 'dataset')
  if (
    roots.length !== 1 ||
    new Set(plan.nodes.map((n) => n.id)).size !== plan.nodes.length ||
    plan.edges.length !== plan.nodes.length - 1 ||
    plan.nodes.some((n) => pathTo(plan, n.id)[0] !== roots[0])
  )
    return '每个节点都需连接到同一数据集'
  for (const n of plan.nodes) {
    if (n.type === 'select_rename') {
      const names = Object.values(n.columns)
      if (
        !names.length ||
        new Set(names).size !== names.length ||
        names.some((v) => typeof v !== 'string' || !keyPattern.test(v))
      )
        return '请选择列并填写互不重复的有效列名'
    }
    if (n.type === 'aggregate') {
      const names = [...(n.groups ?? []), ...n.measures.map((m) => m.alias)]
      if (new Set(names).size !== names.length || n.measures.some((m) => ['sum', 'avg'].includes(m.op) && !m.column))
        return '请选择度量，分组与输出列不能重名'
    }
    if (n.type === 'filter' && !n.parameter && (n.value == null || n.value === '')) return '请填写筛选值或参数名'
  }
}
export function protection(result: NodeResult) {
  return `${formatNumber(result.small_groups)} 个分组人数不足 ${formatNumber(result.min_group_size)}，已隐藏`
}
export function needsConfirmation(node: Step, item?: CanvasItem) {
  return (
    node.type === 'python' &&
    node.code_source === 'ai_draft' &&
    (!item?.confirmations[node.id] ||
      JSON.stringify(item.definition.nodes.find((n) => n.id === node.id)) !== JSON.stringify(node))
  )
}
export function structure(plan: Plan, id: string, dataset: DatasetItem, schema: Results) {
  const path = pathTo(plan, id)
  let columns = Object.keys(dataset.columns),
    dimensions = dataset.group_by
  let grouped = false
  let month = false
  for (const node of path) {
    const result = schema[node.id]
    if (node.type === 'filter' && node.column === 'assessment_month') month = true
    if (node.type === 'aggregate' || node.type === 'sql' || (node.type === 'python' && dataset.person_related))
      grouped = true
    if (result) {
      columns = Object.keys(result.columns)
      dimensions = result.dimensions
      continue
    }
    if (node.type === 'aggregate') {
      dimensions = node.groups ?? []
      columns = [...dimensions, ...node.measures.map((m) => m.alias)]
    }
    if (node.type === 'post_calc') columns = [...columns, node.alias]
    if (node.type === 'select_rename') {
      dimensions = dimensions.flatMap((k) => (typeof node.columns[k] === 'string' ? [node.columns[k]] : []))
      columns = Object.values(node.columns).filter((v) => typeof v === 'string')
    }
    if (node.type === 'sql' || node.type === 'python') {
      columns = []
      dimensions = []
    }
  }
  const personal = dataset.person_related && !grouped
  const assessment = ['metrics', 'results'].includes(dataset.kind)
  const measures = columns.filter((c) => !dimensions.includes(c) && c !== 'assessment_month')
  return { columns, dimensions, measures, personal, grouped, month, assessment, types: schema[id]?.columns }
}
export type Structure = ReturnType<typeof structure>

interface Workspace {
  current: Draft
  past: Draft[]
  future: Draft[]
  saved?: CanvasItem
  schema: Results
  results: Results
  select: (id: string) => void
  edit: (draft: Draft) => void
  undo: () => void
  redo: () => void
  open: (item?: CanvasItem, keepHistory?: boolean) => void
}
// 每次挂载独立持有。历史只含定义，不保存结果、运行参数值和确认凭据。
export function createWorkspace() {
  return createStore<Workspace>((set) => ({
    current: draftOf(),
    past: [],
    future: [],
    schema: {},
    results: {},
    select: (id) => {
      set((s) => ({ current: { ...s.current, selected: id } }))
    },
    edit: (current) => {
      set((s) => ({ current, past: [...s.past.slice(-49), s.current], future: [], results: {} }))
    },
    undo: () => {
      set((s) => {
        const current = s.past.at(-1)
        return current ? { current, past: s.past.slice(0, -1), future: [s.current, ...s.future], results: {} } : s
      })
    },
    redo: () => {
      set((s) => {
        const current = s.future[0]
        return current ? { current, past: [...s.past, s.current], future: s.future.slice(1), results: {} } : s
      })
    },
    open: (saved, keepHistory = false) => {
      set((s) => {
        const current = draftOf(saved)
        if (keepHistory) current.selected = s.current.selected
        return { saved, current, ...(keepHistory ? {} : { past: [], future: [] }), schema: {}, results: {} }
      })
    },
  }))
}
