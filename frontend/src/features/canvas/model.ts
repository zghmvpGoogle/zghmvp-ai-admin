import { z } from 'zod'
import { createStore } from 'zustand'
import type { CanvasItem, DatasetItem, Edge, NodeResult, Parameter, Plan, Position } from '@/api/generated/model'
import { SaveAnalysisCanvasBody } from '@/api/generated/zod/analysis/analysis.zod'
import { formatNumber } from '@/lib/format'
import { allowed, specFor, type Catalogue } from './schema'
import type { Alternative } from './proposal'

export type Step = Plan['nodes'][number]
export type Display = 'table' | 'chart' | 'pivot'
export type Results = Record<string, NodeResult | undefined>
export const modes = { table: '表格', chart: '图表', pivot: '透视表' }
export const parameterLabels = { department: '部门', dimension: '维度文本', number: '数值' }
export const keyPattern = /^[a-z][a-z0-9_]{0,62}$/
const position = z.object({ x: z.number().int(), y: z.number().int() })
export const issueList = z.array(
  z.object({
    code: z.string(),
    node_id: z.string().nullish(),
    edge_id: z.string().nullish(),
    source_node_id: z.string().nullish(),
    port: z.string().nullish(),
    field: z.string().nullish(),
  }),
)
export type Issue = z.infer<typeof issueList>[number]
export interface Draft {
  plan: Plan
  parameters: Parameter[]
  selected: string
  port?: string
}
export function draftOf(item?: CanvasItem): Draft {
  const plan: Plan = item?.definition ?? { schema_version: 2, nodes: [], edges: [] }
  return { plan, parameters: item?.parameters ?? [], selected: plan.nodes.at(-1)?.id ?? '' }
}
export function address(id: string, port: string) {
  return `${id}:${port}`
}
export function incoming(plan: Plan, id: string) {
  return plan.edges
    .filter((e) => e.target === id)
    .sort((a, b) => a.target_port.localeCompare(b.target_port) || a.ordinal - b.ordinal)
}
export function ancestors(plan: Plan, id: string) {
  const nodes = new Map<string, Step>()
  const active = new Set<string>()
  function visit(key: string) {
    if (nodes.has(key)) return
    if (active.has(key)) throw new Error('画布不允许循环连线')
    const node = plan.nodes.find((n) => n.id === key)
    if (!node) throw new Error('找不到上游节点')
    active.add(key)
    for (const e of incoming(plan, key)) visit(e.source)
    active.delete(key)
    nodes.set(key, node)
  }
  if (id) visit(id)
  return [...nodes.values()]
}
// 工作副本经 JSONB 往返后属性次序可能改变。端口、参数与选列顺序仍参与比较。
function canonical(_key: string, value: unknown): unknown {
  if (!value || typeof value !== 'object' || Array.isArray(value) || _key === 'columns') return value
  return Object.fromEntries(Object.entries(value).sort(([a], [b]) => a.localeCompare(b)))
}
export function fingerprint(plan: Plan, id: string) {
  return JSON.stringify(
    ancestors(plan, id).map((n) => [n, incoming(plan, n.id)]),
    canonical,
  )
}
export function locate(plan: Plan, id: string): Position {
  const saved = plan.positions?.[id]
  if (saved) return position.parse(saved)
  const depth = ancestors(plan, id).length
  const lane = plan.nodes.filter((n) => ancestors(plan, n.id).length === depth).findIndex((n) => n.id === id)
  return { x: (depth - 1) * 280, y: lane * 202 }
}
export interface Link {
  source: string
  target: string
  sourceHandle?: string | null
  targetHandle?: string | null
}
export interface Context {
  specs: Catalogue
  dataset: DatasetItem
  schema: Results
}
export function canConnect(plan: Plan, link: Link, ctx: Context, replacing?: string) {
  const { source, target, sourceHandle, targetHandle } = link
  const from = plan.nodes.find((n) => n.id === source),
    to = plan.nodes.find((n) => n.id === target)
  if (!from || !to || !sourceHandle || !targetHandle || source === target) return false
  const output = specFor(ctx.specs, from.type).outputs.find((p) => p.name === sourceHandle)
  const spec = specFor(ctx.specs, to.type),
    input = spec.inputs.find((p) => p.name === targetHandle)
  if (!output || !input || output.kind !== input.kind) return false
  const edges = plan.edges.filter((e) => e.id !== replacing)
  if (
    edges.length >= 128 ||
    edges.some(
      (e) =>
        e.target === target &&
        e.target_port === targetHandle &&
        (!input.multiple || (e.source === source && e.source_port === sourceHandle)),
    )
  )
    return false
  const path = ancestors({ ...plan, edges }, source)
  if (path.some((n) => n.id === target) || !path.some((n) => specFor(ctx.specs, n.type).privacy === 'source'))
    return false
  const upstream = structure(plan, source, ctx.dataset, ctx.schema, ctx.specs, sourceHandle)
  if (!allowed(spec, upstream)) return false
  const candidate = connect(plan, link, replacing)
  // 改接可能令整段下游失去保护汇总。只复用上游未变化的结构。
  for (const n of candidate.nodes) {
    if (n.id === target || !ancestors(candidate, n.id).some((a) => a.id === target)) continue
    for (const e of incoming(candidate, n.id)) {
      const state = structure(candidate, e.source, ctx.dataset, {}, ctx.specs, e.source_port)
      const next = specFor(ctx.specs, n.type)
      if (
        (state.personRelated && next.privacy === 'row_filter') ||
        (state.personal && next.privacy === 'post') ||
        (state.personRelated && state.grouped && next.privacy === 'protect') ||
        (next.requires_grouped && !state.grouped)
      )
        return false
    }
  }
  return true
}
function normalize(edges: Edge[]) {
  return edges.map((e) => ({
    ...e,
    ordinal: edges.filter(
      (other) => other.target === e.target && other.target_port === e.target_port && other.ordinal < e.ordinal,
    ).length,
  }))
}
export function disconnect(plan: Plan, id: string): Plan {
  return { ...plan, edges: normalize(plan.edges.filter((e) => e.id !== id)) }
}
export function connect(plan: Plan, link: Link, replacing?: string): Plan {
  const { source, target, sourceHandle, targetHandle } = link
  if (!sourceHandle || !targetHandle) throw new Error('请选择连接端口')
  const original = plan.edges.find((e) => e.id === replacing)
  const edges = plan.edges.filter((e) => e.id !== replacing)
  let i = 1
  while (edges.some((e) => e.id === `edge_${String(i)}`)) i++
  const ordinal =
    original?.target === target && original.target_port === targetHandle
      ? original.ordinal
      : edges.filter((e) => e.target === target && e.target_port === targetHandle).length
  const edge = {
    id: original?.id ?? `edge_${String(i)}`,
    source,
    source_port: sourceHandle,
    target,
    target_port: targetHandle,
    ordinal,
  }
  return {
    ...plan,
    edges: normalize(original ? plan.edges.map((e) => (e.id === original.id ? edge : e)) : [...edges, edge]),
  }
}
function usesParameter(nodes: Step[], name: string) {
  return nodes.some((n) => 'parameter' in n.config && n.config.parameter === name)
}
export function updateNode(draft: Draft, node: Step, parameter?: Parameter, connection?: Link): Draft {
  const { plan, selected } = draft
  const exists = plan.nodes.some((n) => n.id === node.id)
  const nodes = exists ? plan.nodes.map((n) => (n.id === node.id ? node : n)) : [...plan.nodes, node]
  const positions = { ...plan.positions }
  if (!exists) {
    const parent = selected ? locate(plan, selected) : null
    const point = parent ? { x: parent.x + 280, y: parent.y } : { x: 0, y: 0 }
    const occupied = plan.nodes.map((n) => locate(plan, n.id))
    while (occupied.some((p) => Math.abs(p.x - point.x) < 232 && Math.abs(p.y - point.y) < 182)) point.y += 202
    positions[node.id] = point
  }
  const parameters = draft.parameters.filter((p) => p.name !== parameter?.name && usesParameter(nodes, p.name))
  if (parameter) parameters.push(parameter)
  const next = { ...plan, nodes, positions }
  return {
    selected: node.id,
    plan: connection
      ? connect(next, connection, incoming(plan, node.id).find((e) => e.target_port === connection.targetHandle)?.id)
      : next,
    parameters,
  }
}
export function removeBranch({ plan, selected, parameters }: Draft): Draft {
  const removed = new Set([selected])
  for (let size = 0; size < removed.size;) {
    size = removed.size
    for (const edge of plan.edges)
      if (removed.has(edge.source) && incoming(plan, edge.target).every((e) => removed.has(e.source)))
        removed.add(edge.target)
  }
  const nodes = plan.nodes.filter((n) => !removed.has(n.id))
  return {
    selected: incoming(plan, selected)[0]?.source ?? nodes[0]?.id ?? '',
    parameters: parameters.filter((p) => usesParameter(nodes, p.name)),
    plan: {
      ...plan,
      nodes,
      edges: normalize(plan.edges.filter((e) => !removed.has(e.source) && !removed.has(e.target))),
      positions: Object.fromEntries(Object.entries(plan.positions ?? {}).filter(([id]) => !removed.has(id))),
    },
  }
}
export function missingInputs(plan: Plan, specs: Catalogue): Issue[] {
  return plan.nodes.flatMap((n) =>
    specFor(specs, n.type)
      .inputs.filter((p) => p.required && !plan.edges.some((e) => e.target === n.id && e.target_port === p.name))
      .map((p) => ({ node_id: n.id, port: p.name, code: 'required_input' })),
  )
}
export function validateDraft({ plan, parameters }: Draft, specs?: Catalogue) {
  if (!SaveAnalysisCanvasBody.safeParse({ name: '校验', definition: plan, parameters }).success)
    return '请检查必填项、代码长度与字段名。名称须以小写字母开头，仅含小写字母、数字和下划线，最多 63 位。'
  if (specs && missingInputs(plan, specs).length) return '请连接标记的必填输入端口'
  for (const n of plan.nodes) {
    if (n.type === 'select_rename') {
      const names = Object.values(n.config.columns)
      if (
        !names.length ||
        new Set(names).size !== names.length ||
        names.some((v) => typeof v !== 'string' || !keyPattern.test(v))
      )
        return '请选择列并填写互不重复的有效列名'
    }
    if (n.type === 'chart' && n.config.chart_type === 'pie' && n.config.measures.length !== 1)
      return '饼图只能展示一个度量'
    if (n.type === 'aggregate') {
      const names = [...(n.config.groups ?? []), ...n.config.measures.map((m) => m.alias)]
      if (
        new Set(names).size !== names.length ||
        n.config.measures.some((m) => ['sum', 'avg'].includes(m.op) && !m.column)
      )
        return '请选择度量，分组与输出列不能重名'
    }
    if (
      (n.type === 'filter' || n.type === 'split') &&
      !n.config.parameter &&
      (n.config.value == null || n.config.value === '')
    )
      return '请填写筛选值或参数名'
  }
}
export function protection(result: NodeResult) {
  return `${formatNumber(result.small_groups)} 个分组人数不足 ${formatNumber(result.min_group_size)}，已隐藏`
}
export function savedPythonPending(item?: CanvasItem) {
  return !!item?.definition.nodes.some((node) => node.type === 'python' && !item.confirmations[node.id])
}
export function needsConfirmation(node: Step, item?: CanvasItem) {
  return (
    node.type === 'python' &&
    node.config.code_source === 'ai_draft' &&
    (!item?.confirmations[node.id] ||
      JSON.stringify(
        item.definition.nodes.find((n) => n.id === node.id),
        canonical,
      ) !== JSON.stringify(node, canonical))
  )
}
const aggregation = z.object({
  groups: z.array(z.string()).default([]),
  measures: z.array(z.object({ alias: z.string() })),
})
const rename = z.object({ columns: z.record(z.string(), z.string()) })
const ratio = z.object({ alias: z.string() })
export function structure(
  plan: Plan,
  id: string,
  dataset: DatasetItem,
  schema: Results,
  specs: Catalogue,
  port?: string,
) {
  const path = ancestors(plan, id)
  let columns = Object.keys(dataset.columns),
    dimensions = dataset.group_by
  let grouped = false,
    types: NodeResult['columns'] | undefined
  for (const node of path) {
    const spec = specFor(specs, node.type)
    const channel =
      node.id === id
        ? port
        : plan.edges.find((e) => e.source === node.id && path.some((n) => n.id === e.target))?.source_port
    const result = schema[address(node.id, channel ?? spec.primary)]
    if (spec.privacy === 'protect') grouped = spec.transform !== 'python' || dataset.person_related
    types = result?.columns
    if (result) {
      columns = Object.keys(result.columns)
      dimensions = result.dimensions
      continue
    }
    switch (spec.transform) {
      case 'aggregate': {
        const config = aggregation.safeParse(node.config)
        dimensions = config.success ? config.data.groups : []
        columns = config.success ? [...dimensions, ...config.data.measures.map((m) => m.alias)] : []
        break
      }
      case 'ratio': {
        const parsed = ratio.safeParse(node.config)
        columns = parsed.success ? [...columns, parsed.data.alias] : []
        break
      }
      case 'rename': {
        const mapping = rename.safeParse(node.config).data?.columns ?? {}
        dimensions = dimensions.flatMap((k) => (mapping[k] ? [mapping[k]] : []))
        columns = Object.values(mapping)
        break
      }
      case 'sql':
      case 'python':
        columns = []
        dimensions = []
        break
    }
  }
  return {
    columns,
    dimensions,
    measures: columns.filter((c) => !dimensions.includes(c)),
    personal: dataset.person_related && !grouped,
    grouped,
    personRelated: dataset.person_related,
    types,
  }
}
export type Structure = ReturnType<typeof structure>
interface Workspace {
  workspaceId: string
  revision: string
  comparison?: Alternative
  branch?: Alternative
  proposalId?: string
  draftStatus: string
  draftReady: boolean
  draftUnavailable: boolean
  draftError: string
  conflict: boolean
  validationError: string
  current: Draft
  past: Draft[]
  future: Draft[]
  saved?: CanvasItem
  schema: Results
  results: Results
  issues: Issue[]
  select: (id: string, port?: string) => void
  edit: (draft: Draft, proposalId?: string) => void
  undo: () => void
  redo: () => void
  open: (item?: CanvasItem, keepHistory?: boolean) => void
}
// 每次挂载独立持有。历史只含定义，不保存结果、运行参数值和确认凭据。
function invalidate(s: Workspace, current: Draft) {
  const schema = Object.fromEntries(
    Object.entries(s.schema).filter(([, result]) => {
      if (!result || JSON.stringify(current.parameters) !== JSON.stringify(s.current.parameters)) return false
      const id = result.node_id
      return (
        current.plan.nodes.some((n) => n.id === id) && fingerprint(current.plan, id) === fingerprint(s.current.plan, id)
      )
    }),
  )
  return {
    current,
    schema,
    issues: [],
    results: {},
    validationError: '',
    comparison: undefined,
    proposalId: undefined,
    revision: crypto.randomUUID(),
  }
}
export function createWorkspace() {
  return createStore<Workspace>((set) => ({
    current: draftOf(),
    workspaceId: crypto.randomUUID(),
    revision: crypto.randomUUID(),
    draftStatus: '',
    draftError: '',
    validationError: '',
    conflict: false,
    draftReady: false,
    draftUnavailable: false,
    past: [],
    future: [],
    schema: {},
    results: {},
    issues: [],
    select: (id, port) => {
      set((s) => ({ current: { ...s.current, selected: id, port } }))
    },
    edit: (current, proposalId) => {
      set((s) => ({ ...invalidate(s, current), proposalId, past: [...s.past.slice(-49), s.current], future: [] }))
    },
    undo: () => {
      set((s) => {
        const current = s.past.at(-1)
        return current ? { ...invalidate(s, current), past: s.past.slice(0, -1), future: [s.current, ...s.future] } : s
      })
    },
    redo: () => {
      set((s) => {
        const current = s.future[0]
        return current ? { ...invalidate(s, current), past: [...s.past, s.current], future: s.future.slice(1) } : s
      })
    },
    open: (saved, keepHistory = false) => {
      set((s) => {
        const current = draftOf(saved)
        if (keepHistory) {
          current.selected = s.current.selected
          current.port = s.current.port
        }
        return {
          saved,
          current,
          workspaceId: crypto.randomUUID(),
          revision: crypto.randomUUID(),
          proposalId: undefined,
          comparison: undefined,
          branch: undefined,
          ...(keepHistory ? {} : { past: [], future: [] }),
          schema: {},
          results: {},
          issues: [],
          validationError: '',
        }
      })
    },
  }))
}
