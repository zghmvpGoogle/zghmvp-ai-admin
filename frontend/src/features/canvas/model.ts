import { z } from 'zod'
import { createStore } from 'zustand'
import type {
  CanvasItem,
  DatasetItem,
  Edge,
  NodeResult,
  NodeStatus,
  Parameter,
  Plan,
  Position,
  RunStatus,
} from '@/api/generated/model'
import { SaveAnalysisCanvasBody } from '@/api/generated/zod/analysis/analysis.zod'
import { formatNumber } from '@/lib/format'
import { allowed, specFor, type Catalogue, type Spec } from './schema'
import type { Alternative } from './proposal'

export type Step = Plan['nodes'][number]
export function isSource(node: Step): node is Extract<Step, { type: 'dataset' | 'excel' }> {
  return node.type === 'dataset' || node.type === 'excel'
}
export type Display = 'table' | 'chart' | 'pivot'
export type PortResult = NodeResult & { row_count?: number | null; truncated?: boolean | null }
export type Results = Record<string, PortResult | undefined>
export type MergePort = (runId: string, result: PortResult) => void

// 缺少总数时只能说明实际返回的样本量。隐藏结果的占位行不参与统计。
export function rowSummary(result: PortResult) {
  if (result.schema_only || result.suppressed || result.protected_display) return ''
  const total = result.row_count
  const count = `${formatNumber(result.rows.length)} 行`
  if (total == null) return `${result.truncated ? '样本' : '返回'} ${count}`
  const sample = result.truncated || total > result.rows.length
  return `共 ${formatNumber(total)} 行${sample ? ` · 样本 ${count}` : ''}`
}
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
export function canonical(_key: string, value: unknown): unknown {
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
  datasets: DatasetItem[]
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
  if (path.some((n) => n.id === target) || !path.some((n) => isSource(n) && n.config.dataset_id)) return false
  const upstream = structure(plan, source, ctx.datasets, ctx.schema, ctx.specs, sourceHandle)
  if (!allowed(spec, upstream, targetHandle)) return false
  const candidate = connect(plan, link, replacing)
  // 改接可能令整段下游失去保护汇总。只复用上游未变化的结构。
  for (const n of candidate.nodes) {
    if (n.id === target || !ancestors(candidate, n.id).some((a) => a.id === target)) continue
    for (const e of incoming(candidate, n.id)) {
      const state = structure(candidate, e.source, ctx.datasets, {}, ctx.specs, e.source_port)
      const next = specFor(ctx.specs, n.type)
      if (
        ((next.privacy === 'combine' || next.privacy === 'lookup' || state.lookupPending) &&
          !allowed(next, state, e.target_port)) ||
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
    const parent = selected && !isSource(node) ? locate(plan, selected) : null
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
export function placeNode(draft: Draft, spec: Spec, point?: Position, dataset?: DatasetItem): Draft {
  const { plan, selected, port } = draft
  const source = spec.privacy === 'source'
  let index = source ? 1 : plan.nodes.length + 1
  const identifier = () => (source ? (index === 1 ? 'root' : `root_${String(index)}`) : `step_${String(index)}`)
  while (plan.nodes.some((n) => n.id === identifier())) index++
  const id = identifier()
  // 和恢复个人草稿一样，未配置节点只保留空配置，正式保存时再校验完整契约。
  const config = dataset ? { dataset_id: dataset.id } : {}
  const node = { id, type: spec.type, config_version: spec.config_version, config } as Step
  const input = spec.inputs[0]
  const next = updateNode(
    draft,
    node,
    undefined,
    !point && selected && port && input && plan.edges.length < 128
      ? { source: selected, sourceHandle: port, target: id, targetHandle: input.name }
      : undefined,
  )
  if (point) next.plan.positions = { ...next.plan.positions, [id]: { x: Math.round(point.x), y: Math.round(point.y) } }
  return next
}
export function unconfigured(node: Step) {
  // 追加合并没有配置项，输出默认展示表格。
  return node.type !== 'union' && node.type !== 'output' && !Object.keys(node.config).length
}
export function removeBranch({ plan, selected, parameters }: Draft) {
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
export function missingPorts(plan: Plan, id: string, spec: Spec) {
  const edges = incoming(plan, id)
  return spec.inputs.filter(
    (p) => p.required && edges.filter((e) => e.target_port === p.name).length < (p.multiple ? 2 : 1),
  )
}
export function missingInputs(plan: Plan, specs: Catalogue): Issue[] {
  return plan.nodes.flatMap((n) => {
    const issues: Issue[] = missingPorts(plan, n.id, specFor(specs, n.type)).map((p) => ({
      node_id: n.id,
      port: p.name,
      code: p.multiple ? 'union_inputs' : 'required_input',
    }))
    if (!issues.length && unconfigured(n)) issues.push({ node_id: n.id, code: 'pending_config' })
    if (n.type === 'lookup' && !plan.edges.some((e) => e.source === n.id))
      issues.push({ node_id: n.id, port: 'output', code: 'lookup_needs_protection' })
    return issues
  })
}
export function draftIssues(plan: Plan, specs: Catalogue, issues: Issue[]): Issue[] {
  const local = missingInputs(plan, specs)
  const unresolved = new Set(plan.nodes.filter(unconfigured).map((n) => n.id))
  // 静态推导会移除空配置节点及其连线。端口是否缺线以工作副本为准。
  const waiting = new Set(plan.edges.filter((e) => unresolved.has(e.source)).map((e) => e.target))
  const remaining = issues.filter((issue) => {
    if (issue.node_id && unresolved.has(issue.node_id)) return false
    if (issue.node_id && waiting.has(issue.node_id) && ['required_input', 'union_inputs'].includes(issue.code))
      return false
    return !local.some((p) => p.node_id === issue.node_id && p.code === issue.code && p.port === issue.port)
  })
  for (const id of waiting) {
    if (!local.some((p) => p.node_id === id)) local.push({ node_id: id, code: 'pending_upstream' })
  }
  return [...local, ...remaining]
}
export function describeIssue(plan: Plan, specs: Catalogue, issue: Issue) {
  const node = plan.nodes.find((n) => n.id === issue.node_id)
  if (!node) return issueMessage(issue)
  const spec = specFor(specs, node.type)
  const port = spec.inputs.find((p) => p.name === issue.port)
  const message = issue.code === 'required_input' && port ? `请连接「${port.label}」端口` : issueMessage(issue)
  return `${spec.label}（${node.id}）${message}`
}
export function validateDraft({ plan, parameters }: Draft, specs?: Catalogue) {
  const issue = specs && missingInputs(plan, specs)[0]
  if (issue) return describeIssue(plan, specs, issue)
  if (!SaveAnalysisCanvasBody.safeParse({ name: '校验', definition: plan, parameters }).success)
    return '请检查必填项、代码长度与字段名。名称须以小写字母开头，仅含小写字母、数字和下划线，最多 63 位。'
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
    (node.config.code_source === 'ai_draft' ||
      !!item?.definition.nodes.some((n) => n.type === 'python' && n.id === node.id)) &&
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
const messages: Record<string, string> = {
  person_processing_forbidden: '涉人数据及其汇总结果不能逐行整理',
  text_required: '请选择文本列去除空白',
  unsupported_conversion: '原列类型与目标类型不匹配',
  conversion_failed: '有值无法转换，请检查原列内容和日期格式',
  invalid_fill: '数值列可填零，文本列可填空文本',
  missing_value: '该列存在缺失值，请调整处理方式',
  missing_key: '判重列存在缺失值，请先处理缺失值',
  duplicate_key: '判重列存在重复组合，请检查输入或先去重',
  pending_upstream: '请先完成上游节点配置',
  pending_config: '请双击节点完成配置',
  required_input: '请连接标记的必填输入端口',
  union_inputs: '追加合并至少需要两个输入',
  union_schema: '追加的列名、顺序、类型与分类必须完全一致',
  union_limit: '追加后的行数超出限额，请先筛选',
  missing_department: '请选择保留部门归属的同域明细表',
  person_sources: '一张画布只能有一个涉人入口',
  person_combination: '涉人数据不能关联或追加，请在汇总前使用查维',
  invalid_lookup: '左表须为涉人明细，右表须为非涉人部门表',
  lookup_key: '查维只能用左表的主部门匹配',
  lookup_needs_protection: '查维的每条分支都须直接连接保护汇总',
  partition_not_department: '涉人数据只能按主部门汇总',
  person_reduction_forbidden: '涉人 Python 汇总仅支持 mean 和 sum，请移除 median、std 或 var 后重新校验',
  join_key: '请选择对应输入表中的匹配列',
  join_type: '左右匹配列类型须一致',
  duplicate_right_key: '右表匹配列不能为空，且在同一部门内必须唯一',
  join_cardinality: '匹配结果行数异常，请检查右表唯一键',
  join_columns: '输出列过多或重名，请先选列或改名',
  ordinal: '请检查输入顺序',
}
export function issueMessage(issue: Issue) {
  return messages[issue.code] ?? '请检查端口或配置'
}
export interface Structure {
  columns: string[]
  dimensions: string[]
  measures: string[]
  personal: boolean
  grouped: boolean
  personRelated: boolean
  lookupPending: boolean
  owned: boolean
  types?: NodeResult['columns']
}
export function structure(
  plan: Plan,
  id: string,
  datasets: DatasetItem[],
  schema: Results,
  specs: Catalogue,
  port?: string,
): Structure {
  const memo = new Map<string, Structure>()
  function infer(key: string, channel?: string): Structure {
    const node = plan.nodes.find((n) => n.id === key)
    const dataset =
      node && isSource(node) ? datasets.find((d) => d.id === node.config.dataset_id) : !key ? datasets[0] : undefined
    const person = !!dataset?.person_related
    const empty: Structure = {
      columns: Object.keys(dataset?.columns ?? {}),
      dimensions: dataset?.group_by ?? [],
      measures: [],
      personal: person,
      personRelated: person,
      grouped: false,
      lookupPending: false,
      owned: !!dataset,
    }
    empty.measures = empty.columns.filter((k) => !empty.dimensions.includes(k))
    if (!node) return empty
    const spec = specFor(specs, node.type)
    const addr = address(key, channel ?? spec.primary)
    const cached = memo.get(addr)
    if (cached) return cached
    const edges = incoming(plan, key)
    const inputs = edges.map((e) => infer(e.source, e.source_port))
    const first = inputs[0] ?? empty
    let { columns, dimensions } = first
    const personRelated = first.personRelated || inputs.some((i) => i.personRelated)
    const grouped = spec.privacy === 'protect' ? spec.transform !== 'python' || personRelated : first.grouped
    const owned = first.owned && spec.privacy !== 'protect' && inputs.every((i) => i.owned)
    const result = schema[addr]
    if (result) {
      columns = Object.keys(result.columns)
      dimensions = result.dimensions
    } else
      switch (spec.transform) {
        case 'join':
        case 'lookup': {
          const right = inputs[1]
          if (right && (node.type === 'join' || node.type === 'lookup')) {
            const extra = right.columns.filter((k) => k !== node.config.right_key)
            const name = (k: string) => (first.columns.includes(k) ? `right_${k}` : k)
            columns = [...columns, ...extra.map(name)]
            dimensions = [
              ...dimensions,
              ...extra.filter((k) => node.type === 'lookup' || right.dimensions.includes(k)).map(name),
            ]
          }
          break
        }
        case 'aggregate': {
          const config = aggregation.safeParse(node.config)
          dimensions = config.success ? config.data.groups : []
          columns = config.success ? [...dimensions, ...config.data.measures.map((m) => m.alias)] : []
          break
        }
        case 'formula':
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
    if (
      !result &&
      node.type === 'convert_type' &&
      node.config.target === 'text' &&
      first.measures.includes(node.config.column)
    ) {
      dimensions = [...dimensions, node.config.column]
    }
    const state = {
      columns,
      dimensions,
      measures: columns.filter((c) => !dimensions.includes(c)),
      personal: personRelated && !grouped,
      grouped,
      personRelated,
      lookupPending: spec.privacy === 'lookup',
      owned,
      types: result?.columns,
    }
    memo.set(addr, state)
    return state
  }
  return infer(id, port)
}
interface Run {
  id: string
  candidate: boolean
  started: number
  // 只接收本次请求的输出端口。涉人明细即使误带行数据也只保留列结构。
  ports: Map<string, 'schema' | 'data'>
  state: 'running' | 'succeeded' | 'cancelled' | 'failed'
  nodes: NodeStatus[]
}
export function runPorts(plan: Plan, ctx: Context, target?: string, output?: string) {
  const ports: Run['ports'] = new Map()
  const scope = target ? ancestors(plan, target) : plan.nodes
  const ids = new Set(scope.map((n) => n.id))
  // 单端口预览还会返回本次实际依赖的上游端口，不能纳入同一分流的其他出口。
  const inputs = new Set(plan.edges.filter((e) => ids.has(e.target)).map((e) => address(e.source, e.source_port)))
  for (const node of scope) {
    for (const { name } of specFor(ctx.specs, node.type).outputs) {
      if (target && node.id !== target && !inputs.has(address(node.id, name))) continue
      if (node.id === target && output && output !== name) continue
      const info = structure(plan, node.id, ctx.datasets, ctx.schema, ctx.specs, name)
      ports.set(address(node.id, name), info.personal ? 'schema' : 'data')
    }
  }
  return ports
}
function mergeResults(run: Run, results: Results, ports: PortResult[], final: boolean) {
  const next = { ...results }
  for (const result of ports) {
    const key = address(result.node_id, result.port)
    const access = run.ports.get(key)
    if (!access) continue
    const schema = result.schema_only || access === 'schema'
    const hidden = result.suppressed || !!result.protected_display
    const evidence = final && !run.candidate && !schema ? result.evidence : null
    next[key] =
      schema || hidden
        ? {
            ...result,
            schema_only: schema,
            suppressed: hidden,
            rows: [],
            row_count: undefined,
            truncated: false,
            evidence,
            insight: null,
          }
        : { ...result, evidence }
  }
  return next
}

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
  sqlPending?: string[]
  current: Draft
  past: Draft[]
  future: Draft[]
  saved?: CanvasItem
  schema: Results
  results: Results
  stale: Set<string>
  run?: Run
  beginRun: (id: string, ports: Run['ports'], candidate: boolean) => void
  mergePort: MergePort
  finishRun: (status: RunStatus, ports: PortResult[]) => void
  stopRun: (id: string, state: 'failed' | 'cancelled', nodes?: NodeStatus[]) => void
  clearRun: () => void
  inputEdge?: string
  inspectInput: (edge: string) => void
  issues: Issue[]
  select: (id: string, port?: string) => void
  edit: (draft: Draft, proposalId?: string) => void
  undo: () => void
  redo: () => void
  open: (item?: CanvasItem, keepHistory?: boolean) => void
}
// 每次挂载独立持有。历史只含定义，不保存结果、运行参数值和确认凭据。
function invalidate(s: Workspace, current: Draft) {
  const next = current.plan
  const previous = s.current.plan
  const moved =
    next.nodes === previous.nodes && next.edges === previous.edges && current.parameters === s.current.parameters
  if (moved)
    return {
      current,
      inputEdge: current.selected === s.current.selected ? s.inputEdge : undefined,
      revision: crypto.randomUUID(),
    }
  const unchanged = new Set<string>()
  const signature = (draft: Draft, id: string) => {
    const path = ancestors(draft.plan, id)
    return JSON.stringify(
      [fingerprint(draft.plan, id), draft.parameters.filter((p) => usesParameter(path, p.name))],
      canonical,
    )
  }
  for (const { id } of next.nodes) {
    if (previous.nodes.some((n) => n.id === id) && signature(current, id) === signature(s.current, id))
      unchanged.add(id)
  }
  const schema = Object.fromEntries(Object.entries(s.schema).filter(([, r]) => r && unchanged.has(r.node_id)))
  const results: Results = {}
  const stale = new Set([...s.stale].filter((id) => next.nodes.some((n) => n.id === id)))
  for (const [key, result] of Object.entries(s.results)) {
    if (!result) continue
    // 整图凭据不能随撤销、重做复活，独立分支仍可查看本次运行的行。
    if (unchanged.has(result.node_id) && s.run?.state !== 'running') results[key] = { ...result, evidence: null }
    else if (next.nodes.some((n) => n.id === result.node_id)) stale.add(result.node_id)
  }
  return {
    current,
    inputEdge: undefined,
    schema,
    sqlPending: undefined,
    issues: [],
    results,
    stale,
    run:
      s.run?.state === 'succeeded'
        ? { ...s.run, nodes: s.run.nodes.filter((n) => unchanged.has(n.node_id)) }
        : undefined,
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
    stale: new Set(),
    issues: [],
    beginRun: (id, ports, candidate) => {
      set({
        run: { id, ports, candidate, started: Date.now(), state: 'running', nodes: [] },
        results: {},
        stale: new Set(),
      })
    },
    mergePort: (id, result) => {
      set((s) => {
        const run = s.run
        if (run?.id !== id || run.state !== 'running' || !run.ports.has(address(result.node_id, result.port))) return s
        return { results: mergeResults(run, s.results, [result], false) }
      })
    },
    finishRun: (status, ports) => {
      set((s) => {
        const run = s.run
        if (!run || run.id !== status.run_id || run.state !== 'running') return s
        if (status.state !== 'succeeded')
          return {
            results: {},
            run: { ...run, nodes: status.nodes, state: status.state === 'cancelled' ? 'cancelled' : 'failed' },
          }
        return {
          results: mergeResults(run, s.results, ports, true),
          run: { ...run, nodes: status.nodes, state: 'succeeded' },
        }
      })
    },
    stopRun: (id, state, nodes = []) => {
      set((s) => (s.run?.id === id && s.run.state === 'running' ? { results: {}, run: { ...s.run, state, nodes } } : s))
    },
    clearRun: () => {
      set({ run: undefined, results: {}, stale: new Set() })
    },
    inspectInput: (inputEdge) => {
      set({ inputEdge })
    },
    select: (id, port) => {
      set((s) => ({ inputEdge: undefined, current: { ...s.current, selected: id, port } }))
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
          sqlPending: undefined,
          results: {},
          run: undefined,
          inputEdge: undefined,
          stale: new Set(),
          issues: [],
          validationError: '',
        }
      })
    },
  }))
}
