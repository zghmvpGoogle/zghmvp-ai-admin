import { z } from 'zod'
import { createStore } from 'zustand'
import type {
  CanvasItem,
  DatasetItem,
  DraftContent,
  Edge,
  ErrorCode,
  NodeGroup,
  NodeResult,
  NodeStatus,
  Parameter,
  Plan,
  Position,
  RunParameters,
  RunStatus,
} from '@/api/generated/model'
import { SaveAnalysisCanvasBody } from '@/api/generated/zod/analysis/analysis.zod'
import { ApiError, isGloballyHandledClientError } from '@/lib/api-client'
import { formatNumber } from '@/lib/format'
import {
  allowed,
  databaseInput,
  incompatibleInputReason,
  isOrgMatchNode,
  isPhase3MlNodeType,
  orgMatchNodeSchema,
  orgMatchOutputColumns,
  PHASE3_ML_NODE_LABELS,
  specFor,
  type Catalogue,
  type Spec,
} from './schema'
import type { Alternative } from './proposal'

export type CanvasDensity = 'compact' | 'standard' | 'detailed'
export type CanvasDensityPreference = 'auto' | CanvasDensity
export const CANVAS_DENSITY_LABELS: Readonly<Record<CanvasDensity, string>> = {
  compact: '简洁',
  standard: '标准',
  detailed: '详细',
}
export const CANVAS_DENSITY_PREFERENCE_LABELS: Readonly<Record<CanvasDensityPreference, string>> = {
  auto: '自动',
  compact: '简洁',
  standard: '标准',
  detailed: '详细',
}

/** 按画布缩放比例带滞回解析自动节点密度，防止在阈值边界反复跳动。 */
export function resolveAutoDensityByZoom(zoom: number, current: CanvasDensity = 'standard'): CanvasDensity {
  if (!Number.isFinite(zoom) || zoom <= 0) return current
  if (zoom < 0.65) return 'compact'
  if (zoom >= 1.25) return 'detailed'
  if (current === 'compact' && zoom < 0.72) return 'compact'
  if (current === 'detailed' && zoom >= 1.18) return 'detailed'
  return 'standard'
}

export type Step = Plan['nodes'][number]
export function isDatabaseInput(node: Step): boolean {
  return (node as { type: string }).type === databaseInput
}
export function excelColumnsOf(node: Step): Record<string, 'dimension' | 'measure'> | undefined {
  if (node.type !== 'excel') return undefined
  const raw = (node.config as { columns?: unknown }).columns
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return undefined
  const entries = Object.entries(raw).filter(
    (entry): entry is [string, 'dimension' | 'measure'] => entry[1] === 'dimension' || entry[1] === 'measure',
  )
  return Object.fromEntries(entries)
}
export function sourceConfigured(node: Step): boolean {
  if (node.type === 'dataset') return Boolean(node.config.dataset_id)
  if (node.type === 'excel') return Object.keys(excelColumnsOf(node) ?? {}).length > 0
  return false
}
export function isSource(node: Step): node is Extract<Step, { type: 'dataset' | 'excel' }> {
  return node.type === 'dataset' || node.type === 'excel' || isDatabaseInput(node)
}
const FALLBACK_NODE_LABELS: Record<string, string> = {
  dataset: '读取数据集',
  database_input: '数据库外表',
  excel: 'Excel 输入',
  filter: '筛选',
  split: '分流',
  join: '关联',
  union: '追加合并',
  lookup: '查维',
  org_match: '经办与部门匹配',
  aggregate: '分组汇总',
  post_calc: '比值计算',
  select_rename: '选列与改名',
  sort: '排序',
  trim: '去除空白',
  convert_type: '类型转换',
  missing_values: '缺失值处理',
  validate_unique: '唯一性检查',
  deduplicate: '去重',
  clean: '高级清洗',
  standardize: '业务标准化',
  window_stats: '窗口与统计分析',
  ...PHASE3_ML_NODE_LABELS,
  subflow: '子流程',
  formula: '公式派生',
  sql: 'SQL 查询',
  python: 'Python 计算',
  output: '输出展示',
  chart: '图表展示',
}
export function nodeDisplayName(plan: Plan, nodeId: string, specs?: Catalogue): string {
  const node = plan.nodes.find((n) => n.id === nodeId)
  if (!node) return '未知节点'
  const custom = typeof node.label === 'string' ? node.label.trim() : ''
  if (custom) return custom
  const label = specs?.[node.type]?.label ?? FALLBACK_NODE_LABELS[node.type] ?? '未知节点'
  let order = 0
  for (const candidate of plan.nodes) {
    if (candidate.type === node.type) order += 1
    if (candidate.id === nodeId) break
  }
  return `${label} ${formatNumber(order || 1)}`
}
export interface PlanIntegrityIssue {
  kind: 'invalid_structure' | 'duplicate_node' | 'unknown_node' | 'dangling_edge' | 'cycle'
  nodeId?: string
  edgeId?: string
  nodeType?: string
  message: string
}
export function inspectPlanIntegrity(rawPlan: unknown, specs?: Catalogue): PlanIntegrityIssue[] {
  if (!rawPlan || typeof rawPlan !== 'object') {
    return [{ kind: 'invalid_structure', message: '画布定义格式已损坏，无法解析节点或连线。' }]
  }
  const candidate = rawPlan as { nodes?: unknown; edges?: unknown }
  if (!Array.isArray(candidate.nodes) || !Array.isArray(candidate.edges)) {
    return [{ kind: 'invalid_structure', message: '画布定义格式已损坏，无法解析节点或连线。' }]
  }
  const issues: PlanIntegrityIssue[] = []
  const nodeIds = new Set<string>()
  for (const rawNode of candidate.nodes) {
    if (!rawNode || typeof rawNode !== 'object') {
      issues.push({ kind: 'invalid_structure', message: '画布中存在缺少类型或标识的损坏节点。' })
      continue
    }
    const node = rawNode as { id?: unknown; type?: unknown }
    if (typeof node.id !== 'string' || !node.id || typeof node.type !== 'string' || !node.type) {
      issues.push({ kind: 'invalid_structure', message: '画布中存在缺少类型或标识的损坏节点。' })
      continue
    }
    if (nodeIds.has(node.id)) {
      issues.push({ kind: 'duplicate_node', nodeId: node.id, message: '画布包含重复节点，无法安全渲染。' })
    }
    nodeIds.add(node.id)
    if (specs && !Object.hasOwn(specs, node.type)) {
      issues.push({
        kind: 'unknown_node',
        nodeId: node.id,
        nodeType: node.type,
        message: `画布包含当前目录不支持的节点类型（${node.type}），无法继续编辑。`,
      })
    }
  }
  const validEdges: Array<{ source: string; target: string }> = []
  for (const rawEdge of candidate.edges) {
    if (!rawEdge || typeof rawEdge !== 'object') {
      issues.push({ kind: 'invalid_structure', message: '画布中存在格式损坏的连线。' })
      continue
    }
    const edge = rawEdge as { id?: unknown; source?: unknown; target?: unknown }
    if (typeof edge.source !== 'string' || typeof edge.target !== 'string') {
      issues.push({ kind: 'invalid_structure', message: '画布中存在格式损坏的连线。' })
      continue
    }
    if (!nodeIds.has(edge.source) || !nodeIds.has(edge.target)) {
      issues.push({
        kind: 'dangling_edge',
        edgeId: typeof edge.id === 'string' ? edge.id : undefined,
        message: '画布存在指向不存在节点的悬空连线，无法安全渲染。',
      })
      continue
    }
    validEdges.push({ source: edge.source, target: edge.target })
  }
  // 深度优先检测环路，避免在渲染与布局阶段抛出未捕获异常。
  const state = new Map<string, 1 | 2>()
  const outgoing = new Map<string, string[]>()
  for (const edge of validEdges) {
    const list = outgoing.get(edge.source) ?? []
    list.push(edge.target)
    outgoing.set(edge.source, list)
  }
  function hasCycleFrom(id: string): boolean {
    state.set(id, 1)
    for (const next of outgoing.get(id) ?? []) {
      const mark = state.get(next)
      if (mark === 1) return true
      if (!mark && hasCycleFrom(next)) return true
    }
    state.set(id, 2)
    return false
  }
  for (const id of nodeIds) {
    if (!state.has(id) && hasCycleFrom(id)) {
      issues.push({ kind: 'cycle', message: '画布存在循环连线，无法继续编辑或运行。' })
      break
    }
  }
  return issues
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
export function safeAncestors(plan: Plan, id: string) {
  const nodes = new Map<string, Step>()
  const active = new Set<string>()
  function visit(key: string) {
    if (nodes.has(key) || active.has(key)) return
    const node = plan.nodes.find((n) => n.id === key)
    if (!node) return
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
function stripNodeLabel(node: Step): Step {
  const copy = { ...node }
  delete copy.label
  return copy
}

export interface ChartAvailableSchema {
  dimensions?: readonly string[]
  measures?: readonly string[]
}

/**
 * 严格对齐后端 backend/app/engine/analytics/plan.py:820-872 的图表配置合法性校验：
 * - 非法度量基数、残留 secondary_axis、漏斗无轴、无维度单度量热力图、有上游维度却缺 axis 等情形一律返回 false。
 */
export function isValidChartConfig(
  config: {
    chart_type?: string | null
    axis?: string | null
    secondary_axis?: string | null
    measures?: readonly string[]
  },
  available?: ChartAvailableSchema,
): boolean {
  const measures = config.measures ?? []
  if (measures.length < 1 || new Set(measures).size !== measures.length) return false
  if (available?.measures && !measures.every((m) => available.measures?.includes(m))) {
    return false
  }
  const axis = config.axis ?? null
  const secondaryAxis = config.secondary_axis ?? null
  const hasDimsKnown = available?.dimensions !== undefined
  const dims = available?.dimensions ?? []
  const axisAllowed = (a: string | null) =>
    !hasDimsKnown ? true : dims.length > 0 ? a !== null && dims.includes(a) : a === null
  const chartType = config.chart_type ?? 'bar'

  switch (chartType) {
    case 'bar':
    case 'line':
    case 'pie':
    case 'table':
      if (secondaryAxis !== null) return false
      if (!axisAllowed(axis)) return false
      if (chartType === 'pie' && measures.length !== 1) return false
      return true
    case 'scatter':
      if (secondaryAxis !== null) return false
      if (axis !== null && hasDimsKnown && !dims.includes(axis)) return false
      return measures.length >= 2
    case 'heatmap':
      if (secondaryAxis !== null) {
        if (axis === null || secondaryAxis === axis) return false
        if (hasDimsKnown && (!dims.includes(axis) || !dims.includes(secondaryAxis))) return false
        return measures.length === 1
      }
      if (!axisAllowed(axis)) return false
      if (axis === null && measures.length < 2) return false
      return true
    case 'funnel':
      if (secondaryAxis !== null) return false
      if (axis === null) return false
      if (hasDimsKnown && !dims.includes(axis)) return false
      return measures.length === 1
    case 'boxplot':
    case 'kpi':
      if (secondaryAxis !== null) return false
      if (axis !== null && hasDimsKnown && !dims.includes(axis)) return false
      return true
    default:
      return false
  }
}

function resolveChartAvailableSchema(
  plan: Plan,
  chartNodeId: string,
  results?: Results,
  schema?: Results,
): ChartAvailableSchema | undefined {
  if (!results && !schema) return undefined
  const upEdge = incoming(plan, chartNodeId)[0]
  const upKey = upEdge ? address(upEdge.source, upEdge.source_port) : ''
  const ref =
    (upKey ? (results?.[upKey] ?? schema?.[upKey]) : undefined) ??
    results?.[address(chartNodeId, 'output')] ??
    schema?.[address(chartNodeId, 'output')]
  if (!ref) return undefined
  const colNames = Object.keys(ref.columns)
  return {
    dimensions: ref.dimensions,
    measures: colNames.filter((c) => !ref.dimensions.includes(c)),
  }
}

function stripPureChartDisplay(node: Step, available?: ChartAvailableSchema): Step {
  const base = stripNodeLabel(node)
  if (base.type !== 'chart' || !isValidChartConfig(base.config, available)) {
    return base
  }
  return {
    ...base,
    config: {
      axis: base.config.axis ?? null,
      secondary_axis: base.config.secondary_axis ?? null,
      measures: base.config.measures,
    },
  }
}

function executionFingerprint(plan: Plan, id: string, results?: Results, schema?: Results) {
  return JSON.stringify(
    safeAncestors(plan, id).map((n) => [
      n.type === 'chart'
        ? stripPureChartDisplay(n, resolveChartAvailableSchema(plan, n.id, results, schema))
        : stripNodeLabel(n),
      incoming(plan, n.id),
    ]),
    canonical,
  )
}

function normalizeNodeForCompare(node: Step): Step {
  const trimmed = typeof node.label === 'string' ? node.label.trim() : ''
  if (trimmed) return { ...node, label: trimmed }
  return stripNodeLabel(node)
}

export function normalizeDraftForCompare(draft: Pick<Draft, 'plan' | 'parameters'>) {
  const { positions, groups, nodes, ...rest } = draft.plan
  const entries = Object.entries(positions ?? {})
    .filter(([, p]) => p != null)
    .sort(([a], [b]) => a.localeCompare(b))
  const normalizedGroups = (groups ?? [])
    .filter((g) => (g.node_ids?.length ?? 0) > 0)
    .map((g) => ({
      id: g.id,
      label: g.label.trim(),
      node_ids: [...(g.node_ids ?? [])],
      ...(g.color ? { color: g.color } : {}),
      collapsed: Boolean(g.collapsed),
    }))
    .sort((a, b) => a.id.localeCompare(b.id))
  const normalizedNodes = nodes.map(normalizeNodeForCompare)
  const normalizedPlan = {
    ...rest,
    nodes: normalizedNodes,
    ...(entries.length ? { positions: Object.fromEntries(entries) } : {}),
    ...(normalizedGroups.length ? { groups: normalizedGroups } : {}),
  }
  const normalizedParameters = [...draft.parameters].sort(
    (a, b) => a.name.localeCompare(b.name) || a.kind.localeCompare(b.kind),
  )
  return { plan: normalizedPlan, parameters: normalizedParameters }
}
export function isDraftEqual(
  left: Pick<Draft, 'plan' | 'parameters'>,
  right: Pick<Draft, 'plan' | 'parameters'>,
): boolean {
  return (
    JSON.stringify(normalizeDraftForCompare(left), canonical) ===
    JSON.stringify(normalizeDraftForCompare(right), canonical)
  )
}
export function isDraftDirty(current: Pick<Draft, 'plan' | 'parameters'>, saved?: CanvasItem): boolean {
  if (!saved) return current.plan.nodes.length > 0 || current.parameters.length > 0
  return !isDraftEqual(current, { plan: saved.definition, parameters: saved.parameters ?? [] })
}
export function fingerprint(plan: Plan, id: string) {
  return JSON.stringify(
    safeAncestors(plan, id).map((n) => [stripNodeLabel(n), incoming(plan, n.id)]),
    canonical,
  )
}
// 与后端 execution.lineage 保持一致：纳入全部参数声明、祖先节点及端口连线，忽略坐标、自定义别名、旁支与边 ID。
export function codeLineage(plan: Plan, parameters: Parameter[], target: string) {
  const params = [...parameters]
    .map((p) => [p.name, p.kind] as const)
    .sort((a, b) => a[0].localeCompare(b[0]) || a[1].localeCompare(b[1]))
  const nodes = [...safeAncestors(plan, target)]
    .sort((a, b) => a.id.localeCompare(b.id))
    .map((n) => [
      n.id,
      stripNodeLabel(n),
      incoming(plan, n.id).map((e) => [e.source, e.source_port, e.target_port, e.ordinal] as const),
    ])
  return JSON.stringify([params, nodes], canonical)
}
export function locate(plan: Plan, id: string): Position {
  const saved = plan.positions?.[id]
  if (saved) {
    const parsed = position.safeParse(saved)
    if (parsed.success) return parsed.data
  }
  const depth = safeAncestors(plan, id).length
  const lane = plan.nodes.filter((n) => safeAncestors(plan, n.id).length === depth).findIndex((n) => n.id === id)
  return { x: Math.max(0, depth - 1) * 300, y: Math.max(0, lane) * 236 }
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
export function canConnectReason(plan: Plan, link: Link, ctx: Context, replacing?: string): string | null {
  const { source, target, sourceHandle, targetHandle } = link
  if (source === target) return '不能将节点连接到自身'
  const from = plan.nodes.find((n) => n.id === source),
    to = plan.nodes.find((n) => n.id === target)
  if (!from || !to || !sourceHandle || !targetHandle) return '请选择有效的输出与输入端口'
  const output = specFor(ctx.specs, from.type).outputs.find((p) => p.name === sourceHandle)
  const spec = specFor(ctx.specs, to.type),
    input = spec.inputs.find((p) => p.name === targetHandle)
  if (!output || !input || output.kind !== input.kind) return '所选端口类型不兼容'
  const edges = plan.edges.filter((e) => e.id !== replacing)
  if (edges.length >= 128) return '画布连线数已达上限（128 条）'
  if (edges.some((e) => e.target === target && e.target_port === targetHandle && !input.multiple)) {
    return '该输入端口已有连线，请先断开或直接改接'
  }
  if (
    edges.some(
      (e) =>
        e.target === target &&
        e.target_port === targetHandle &&
        input.multiple &&
        e.source === source &&
        e.source_port === sourceHandle,
    )
  ) {
    return '该端口已连接同一来源，不能重复连接'
  }
  const path = ancestors({ ...plan, edges }, source)
  if (path.some((n) => n.id === target)) return '画布不允许循环连线'
  if (!path.some((n) => sourceConfigured(n))) return '请先为上游数据来源选择数据集或本地表格后再连线'
  const upstream = structure(plan, source, ctx.datasets, ctx.schema, ctx.specs, sourceHandle)
  const incompatible = incompatibleInputReason(spec, upstream, targetHandle)
  if (incompatible) return incompatible
  const candidate = connect(plan, link, replacing)
  // 改接可能令整段下游失去保护汇总或文本匹配列。只复用上游未变化的结构。
  for (const n of candidate.nodes) {
    if (n.id === target || !ancestors(candidate, n.id).some((a) => a.id === target)) continue
    for (const e of incoming(candidate, n.id)) {
      const state = structure(candidate, e.source, ctx.datasets, {}, ctx.specs, e.source_port)
      const next = specFor(ctx.specs, n.type)
      if (next.type === 'org_match' && state.columns.length > 0 && state.dimensions.length === 0) {
        return '改接后下游经办与部门匹配节点将缺少必需的文本匹配列'
      }
      if (
        ((next.privacy === 'combine' || next.privacy === 'lookup' || state.lookupPending) &&
          !allowed(next, state, e.target_port)) ||
        (state.personRelated && isPhase3MlNodeType(next.type)) ||
        (state.personRelated && next.privacy === 'row_filter') ||
        (state.personal && next.privacy === 'post') ||
        (state.personRelated && state.grouped && next.privacy === 'protect') ||
        (next.requires_grouped && !state.grouped)
      )
        return '改接后下游节点将违反分组或隐私保护规则'
    }
  }
  return null
}

export function canConnect(plan: Plan, link: Link, ctx: Context, replacing?: string) {
  return canConnectReason(plan, link, ctx, replacing) === null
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
export function requiredParametersForNode(plan: Plan, parameters: readonly Parameter[], nodeId: string): string[] {
  if (parameters.length === 0) return []
  const path = safeAncestors(plan, nodeId)
  return parameters.filter((p) => usesParameter(path, p.name)).map((p) => p.name)
}
export function cloneRunParameters(values?: RunParameters): RunParameters {
  if (!values) return {}
  return Object.fromEntries(Object.entries(values).filter(([, value]) => value !== undefined))
}
export function serializeRunParameters(values?: RunParameters): string {
  const cloned = cloneRunParameters(values)
  const sortedEntries = Object.entries(cloned).sort(([a], [b]) => a.localeCompare(b))
  return JSON.stringify(Object.fromEntries(sortedEntries))
}
export function formatRunParametersSummary(values?: RunParameters): string {
  const entries = Object.entries(cloneRunParameters(values)).sort(([a], [b]) => a.localeCompare(b))
  if (entries.length === 0) return '无运行参数'
  return entries
    .map(([key, value]) => {
      const formatted =
        value === null
          ? '空'
          : typeof value === 'boolean'
            ? value
              ? '是'
              : '否'
            : typeof value === 'number' || typeof value === 'string'
              ? String(value)
              : JSON.stringify(value)
      return `${key}=${formatted}`
    })
    .join('，')
}
export function updateNode(draft: Draft, node: Step, parameter?: Parameter, connection?: Link): Draft {
  const { plan, selected } = draft
  const exists = plan.nodes.some((n) => n.id === node.id)
  const nodes = exists ? plan.nodes.map((n) => (n.id === node.id ? node : n)) : [...plan.nodes, node]
  const positions = { ...plan.positions }
  if (!exists) {
    const parent = selected && !isSource(node) ? locate(plan, selected) : null
    const point = parent ? { x: parent.x + 300, y: parent.y } : { x: 0, y: 0 }
    const occupied = plan.nodes.map((n) => locate(plan, n.id))
    while (occupied.some((p) => Math.abs(p.x - point.x) < 260 && Math.abs(p.y - point.y) < 216)) point.y += 236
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
  // 追加合并没有配置项，输出默认展示表格；Excel 节点以是否已挂载列结构为准；子流程以是否绑定有效子流程为准。
  if (node.type === 'excel') return Object.keys(excelColumnsOf(node) ?? {}).length === 0
  if (node.type === 'subflow') {
    const cfg = node.config as { subflow_id?: unknown; steps?: unknown }
    return typeof cfg.subflow_id !== 'string' || !cfg.subflow_id || !Array.isArray(cfg.steps) || cfg.steps.length === 0
  }
  return node.type !== 'union' && node.type !== 'output' && !Object.keys(node.config).length
}
function pruneGroups(groups: NodeGroup[] | undefined, removed: ReadonlySet<string>): NodeGroup[] | undefined {
  if (!groups?.length) return groups
  const next = groups
    .map((group) => ({
      ...group,
      node_ids: (group.node_ids ?? []).filter((id) => !removed.has(id)),
    }))
    .filter((group) => group.node_ids.length > 0)
  return next.length > 0 ? next : undefined
}
export function createNodeGroup(
  draft: Draft,
  nodeIds: readonly string[],
  label?: string,
): { draft: Draft; group: NodeGroup } | { error: string } {
  const existingNodeIds = new Set(draft.plan.nodes.map((n) => n.id))
  const uniqueIds = [...new Set(nodeIds)].filter((id) => existingNodeIds.has(id))
  if (uniqueIds.length === 0) return { error: '请先选择至少一个节点进行编组' }
  const existingGroups = draft.plan.groups ?? []
  const cleanedGroups = pruneGroups(existingGroups, new Set(uniqueIds)) ?? []
  if (cleanedGroups.length >= 32) return { error: '画布节点组数量已达上限（32 组）' }
  const usedIds = new Set(cleanedGroups.map((g) => g.id))
  let seq = cleanedGroups.length + 1
  while (usedIds.has(`group_${String(seq)}`)) seq += 1
  const id = `group_${String(seq)}`
  const resolvedLabel = (label?.trim() || `节点组 ${formatNumber(seq)}`).slice(0, 40)
  const group: NodeGroup = {
    id,
    label: resolvedLabel,
    node_ids: uniqueIds,
    collapsed: false,
  }
  return {
    group,
    draft: {
      ...draft,
      plan: {
        ...draft.plan,
        groups: [...cleanedGroups, group],
      },
    },
  }
}
export function renameNodeGroup(draft: Draft, groupId: string, nextLabel: string): Draft {
  const trimmed = nextLabel.trim().slice(0, 40)
  if (!trimmed || !draft.plan.groups?.some((g) => g.id === groupId)) return draft
  return {
    ...draft,
    plan: {
      ...draft.plan,
      groups: draft.plan.groups.map((g) => (g.id === groupId ? { ...g, label: trimmed } : g)),
    },
  }
}
export function toggleNodeGroupCollapsed(draft: Draft, groupId: string): Draft {
  if (!draft.plan.groups?.some((g) => g.id === groupId)) return draft
  return {
    ...draft,
    plan: {
      ...draft.plan,
      groups: draft.plan.groups.map((g) => (g.id === groupId ? { ...g, collapsed: !g.collapsed } : g)),
    },
  }
}
export function ungroupNodes(draft: Draft, groupId: string): Draft {
  if (!draft.plan.groups?.some((g) => g.id === groupId)) return draft
  const next = draft.plan.groups.filter((g) => g.id !== groupId)
  return {
    ...draft,
    plan: {
      ...draft.plan,
      groups: next.length > 0 ? next : undefined,
    },
  }
}
export function affectedByRemoveBranch(plan: Plan, selected: string): Step[] {
  if (!selected || !plan.nodes.some((n) => n.id === selected)) return []
  const removed = new Set([selected])
  for (let size = 0; size < removed.size;) {
    size = removed.size
    for (const edge of plan.edges)
      if (removed.has(edge.source) && incoming(plan, edge.target).every((e) => removed.has(e.source)))
        removed.add(edge.target)
  }
  return plan.nodes.filter((n) => removed.has(n.id))
}
export function removeBranch({ plan, selected, parameters }: Draft) {
  const removed = new Set(affectedByRemoveBranch(plan, selected).map((n) => n.id))
  const nodes = plan.nodes.filter((n) => !removed.has(n.id))
  return {
    selected: incoming(plan, selected)[0]?.source ?? nodes[0]?.id ?? '',
    parameters: parameters.filter((p) => usesParameter(nodes, p.name)),
    plan: {
      ...plan,
      nodes,
      edges: normalize(plan.edges.filter((e) => !removed.has(e.source) && !removed.has(e.target))),
      positions: Object.fromEntries(Object.entries(plan.positions ?? {}).filter(([id]) => !removed.has(id))),
      groups: pruneGroups(plan.groups, removed),
    },
  }
}
export function removeNodeOnly({ plan, selected, parameters }: Draft): Draft {
  const nodes = plan.nodes.filter((n) => n.id !== selected)
  const removed = new Set([selected])
  return {
    selected: incoming(plan, selected)[0]?.source ?? nodes[0]?.id ?? '',
    parameters: parameters.filter((p) => usesParameter(nodes, p.name)),
    plan: {
      ...plan,
      nodes,
      edges: normalize(plan.edges.filter((e) => e.source !== selected && e.target !== selected)),
      positions: Object.fromEntries(Object.entries(plan.positions ?? {}).filter(([id]) => id !== selected)),
      groups: pruneGroups(plan.groups, removed),
    },
  }
}

export function removeNodes({ plan, selected, parameters }: Draft, nodeIds: readonly string[]): Draft {
  const removed = new Set(nodeIds)
  if (removed.size === 0) return { plan, selected, parameters }
  const nodes = plan.nodes.filter((n) => !removed.has(n.id))
  const nextSelected = removed.has(selected) ? (nodes[0]?.id ?? '') : selected
  return {
    selected: nextSelected,
    parameters: parameters.filter((p) => usesParameter(nodes, p.name)),
    plan: {
      ...plan,
      nodes,
      edges: normalize(plan.edges.filter((e) => !removed.has(e.source) && !removed.has(e.target))),
      positions: Object.fromEntries(Object.entries(plan.positions ?? {}).filter(([id]) => !removed.has(id))),
      groups: pruneGroups(plan.groups, removed),
    },
  }
}

export function insertNodeOnEdge(
  draft: Draft,
  edgeId: string,
  spec: Spec,
  ctx: Context,
): { draft: Draft; nodeId: string } | { error: string } {
  const edge = draft.plan.edges.find((e) => e.id === edgeId)
  if (!edge) return { error: '找不到目标连线' }
  if (!spec.can_add || !spec.inputs.length || !spec.outputs.length) {
    return { error: `「${spec.label}」不支持插入到连线中点` }
  }
  if (draft.plan.nodes.length >= 64) return { error: '画布节点数已达上限（64 个）' }
  if (draft.plan.edges.length >= 128) return { error: '画布连线数已达上限（128 条）' }

  const fromPos = locate(draft.plan, edge.source)
  const toPos = locate(draft.plan, edge.target)
  const midPoint: Position = {
    x: Math.round((fromPos.x + toPos.x) / 2),
    y: Math.round((fromPos.y + toPos.y) / 2),
  }

  let index = draft.plan.nodes.length + 1
  while (draft.plan.nodes.some((n) => n.id === `step_${String(index)}`)) index += 1
  const newId = `step_${String(index)}`
  const newNode = { id: newId, type: spec.type, config_version: spec.config_version, config: {} } as Step
  const firstInput = spec.inputs[0]
  if (!firstInput) return { error: `「${spec.label}」缺少输入端口` }

  // 先拆除原边并在中点放置新节点，再校验两段连线是否符合数据流与隐私规则
  const planWithNode: Plan = {
    ...draft.plan,
    nodes: [...draft.plan.nodes, newNode],
    edges: draft.plan.edges.filter((e) => e.id !== edgeId),
    positions: { ...draft.plan.positions, [newId]: midPoint },
  }
  const firstReason = canConnectReason(
    planWithNode,
    { source: edge.source, sourceHandle: edge.source_port, target: newId, targetHandle: firstInput.name },
    ctx,
  )
  if (firstReason) return { error: firstReason }
  const planFirst = connect(planWithNode, {
    source: edge.source,
    sourceHandle: edge.source_port,
    target: newId,
    targetHandle: firstInput.name,
  })
  const secondReason = canConnectReason(
    planFirst,
    { source: newId, sourceHandle: spec.primary, target: edge.target, targetHandle: edge.target_port },
    ctx,
  )
  if (secondReason) return { error: secondReason }
  const planSecond = connect(planFirst, {
    source: newId,
    sourceHandle: spec.primary,
    target: edge.target,
    targetHandle: edge.target_port,
  })
  return {
    nodeId: newId,
    draft: {
      ...draft,
      selected: newId,
      port: spec.primary,
      plan: planSecond,
    },
  }
}

export function duplicateNodes(
  draft: Draft,
  nodeIds: readonly string[],
  ctx: Context,
): { draft: Draft; pastedIds: string[] } | { error: string } {
  const idSet = new Set(nodeIds)
  const sources = draft.plan.nodes.filter((n) => idSet.has(n.id))
  if (!sources.length) return { error: '请先选择要复制的节点' }
  if (draft.plan.nodes.length + sources.length > 64) {
    return { error: '复制后将超出画布 64 个节点上限' }
  }

  for (const node of sources) {
    const spec = ctx.specs[node.type]
    if (!spec?.can_add) {
      return { error: `选区包含当前权限不可新增的节点（${nodeDisplayName(draft.plan, node.id, ctx.specs)}）` }
    }
  }

  const existingPersonCount = draft.plan.nodes.filter(
    (n) => n.type === 'dataset' && ctx.datasets.some((d) => d.id === n.config.dataset_id && d.person_related),
  ).length
  const copiedPersonCount = sources.filter(
    (n) => n.type === 'dataset' && ctx.datasets.some((d) => d.id === n.config.dataset_id && d.person_related),
  ).length
  if (existingPersonCount + copiedPersonCount > 1) {
    return { error: '全图最多只能包含一个涉人数据入口，无法复制涉人来源节点' }
  }

  const idMap = new Map<string, string>()
  const existingIds = new Set(draft.plan.nodes.map((n) => n.id))
  const nextNodes: Step[] = [...draft.plan.nodes]
  const nextPositions: Record<string, unknown> = { ...(draft.plan.positions ?? {}) }
  const pastedIds: string[] = []

  for (const orig of sources) {
    const isSrc = isSource(orig)
    let seq = isSrc ? 1 : nextNodes.length + 1
    const makeId = () => (isSrc ? (seq === 1 ? 'root' : `root_${String(seq)}`) : `step_${String(seq)}`)
    while (existingIds.has(makeId())) seq += 1
    const clonedId = makeId()
    existingIds.add(clonedId)
    idMap.set(orig.id, clonedId)
    pastedIds.push(clonedId)

    const clonedConfig = structuredClone(orig.config)
    const clonedNode = {
      ...orig,
      id: clonedId,
      config: clonedConfig,
    } as Step
    nextNodes.push(clonedNode)

    const basePos = locate(draft.plan, orig.id)
    nextPositions[clonedId] = { x: Math.round(basePos.x + 48), y: Math.round(basePos.y + 48) }
  }

  let nextPlan: Plan = {
    ...draft.plan,
    nodes: nextNodes,
    positions: nextPositions,
  }

  const internalEdges = draft.plan.edges.filter((e) => idSet.has(e.source) && idSet.has(e.target))
  for (const edge of internalEdges) {
    const mappedSource = idMap.get(edge.source)
    const mappedTarget = idMap.get(edge.target)
    if (!mappedSource || !mappedTarget) continue
    if (
      canConnect(
        nextPlan,
        {
          source: mappedSource,
          sourceHandle: edge.source_port,
          target: mappedTarget,
          targetHandle: edge.target_port,
        },
        ctx,
      )
    ) {
      nextPlan = connect(nextPlan, {
        source: mappedSource,
        sourceHandle: edge.source_port,
        target: mappedTarget,
        targetHandle: edge.target_port,
      })
    }
  }

  return {
    pastedIds,
    draft: {
      ...draft,
      selected: pastedIds[pastedIds.length - 1] ?? draft.selected,
      plan: nextPlan,
    },
  }
}

/**
 * 一键将目标节点的上游处理分支复制为独立对比分支（BL-014B）：
 * - 共享原始数据来源节点（不重复复制涉人或外部表入口），仅复制分叉后的全部中间处理/聚合节点与连线；
 * - 若目标节点本身为非涉人来源节点，则回退复制该来源节点本身；
 * - 保留原分支节点与配置完整不动，新分支末端自动附加「（对比）」标签并向下错开布局。
 */
export function cloneBranchAsComparison(
  draft: Draft,
  targetNodeId: string,
  ctx: Context,
):
  | {
      draft: Draft
      originalTerminalId: string
      clonedTerminalId: string
      clonedIds: string[]
    }
  | { error: string } {
  const targetNode = draft.plan.nodes.find((n) => n.id === targetNodeId)
  if (!targetNode) return { error: '请先选择要复制为对比分支的节点' }

  const ancestors = safeAncestors(draft.plan, targetNodeId)
  const ancestorIds = new Set(ancestors.map((n) => n.id))
  const nonSourceAncestors = ancestors.filter((n) => !isSource(n))

  // 若选中节点本身即为数据来源（尚无下游处理步骤），仅对非涉人来源执行单节点对比复制
  const nodesToClone = nonSourceAncestors.length > 0 ? nonSourceAncestors : [targetNode]
  if (draft.plan.nodes.length + nodesToClone.length > 64) {
    return { error: '复制对比分支后将超出画布 64 个节点上限' }
  }

  for (const node of nodesToClone) {
    const spec = ctx.specs[node.type]
    if (!spec?.can_add) {
      return { error: `该分支包含当前权限不可新增的节点（${nodeDisplayName(draft.plan, node.id, ctx.specs)}）` }
    }
  }

  const existingPersonCount = draft.plan.nodes.filter(
    (n) => n.type === 'dataset' && ctx.datasets.some((d) => d.id === n.config.dataset_id && d.person_related),
  ).length
  const copiedPersonCount = nodesToClone.filter(
    (n) => n.type === 'dataset' && ctx.datasets.some((d) => d.id === n.config.dataset_id && d.person_related),
  ).length
  if (existingPersonCount + copiedPersonCount > 1) {
    return { error: '全图最多只能包含一个涉人数据入口，请从涉人来源的下游步骤复制对比分支' }
  }

  const cloneIdSet = new Set(nodesToClone.map((n) => n.id))
  const existingIds = new Set(draft.plan.nodes.map((n) => n.id))
  const idMap = new Map<string, string>()
  const nextNodes: Step[] = [...draft.plan.nodes]
  const nextPositions: Record<string, unknown> = { ...(draft.plan.positions ?? {}) }
  const clonedIds: string[] = []

  const allYs = draft.plan.nodes.map((n) => locate(draft.plan, n.id).y)
  const cloneYs = nodesToClone.map((n) => locate(draft.plan, n.id).y)
  const minCloneY = cloneYs.length > 0 ? Math.min(...cloneYs) : 0
  const maxCanvasY = allYs.length > 0 ? Math.max(...allYs) : 0
  const offsetY = Math.max(150, maxCanvasY - minCloneY + 140)

  for (const orig of nodesToClone) {
    const isSrc = isSource(orig)
    let seq = isSrc ? 1 : nextNodes.length + 1
    const makeId = () => (isSrc ? (seq === 1 ? 'root' : `root_${String(seq)}`) : `step_${String(seq)}`)
    while (existingIds.has(makeId())) seq += 1
    const clonedId = makeId()
    existingIds.add(clonedId)
    idMap.set(orig.id, clonedId)
    clonedIds.push(clonedId)

    const clonedConfig = structuredClone(orig.config)
    const isTerminal = orig.id === targetNodeId
    const baseName = orig.label?.trim() || nodeDisplayName(draft.plan, orig.id, ctx.specs)
    const comparisonLabel = isTerminal
      ? baseName.endsWith('（对比）')
        ? baseName
        : `${baseName.slice(0, 34)}（对比）`
      : orig.label

    const clonedNode = {
      ...orig,
      id: clonedId,
      ...(comparisonLabel ? { label: comparisonLabel } : {}),
      config: clonedConfig,
    } as Step
    nextNodes.push(clonedNode)

    const basePos = locate(draft.plan, orig.id)
    nextPositions[clonedId] = { x: Math.round(basePos.x), y: Math.round(basePos.y + offsetY) }
  }

  let nextPlan: Plan = {
    ...draft.plan,
    nodes: nextNodes,
    positions: nextPositions,
  }

  // 预先按拓扑顺序与 (target_port, ordinal) 排序收集待复制连线，先校验边数上限与全部可连性，绝不落半截分支
  const topoRank = new Map<string, number>(ancestors.map((n, idx) => [n.id, idx]))
  const relevantEdges = draft.plan.edges
    .filter((e) => ancestorIds.has(e.source) && cloneIdSet.has(e.target))
    .sort((a, b) => {
      const rankDiff = (topoRank.get(a.target) ?? 0) - (topoRank.get(b.target) ?? 0)
      if (rankDiff !== 0) return rankDiff
      const portDiff = a.target_port.localeCompare(b.target_port)
      if (portDiff !== 0) return portDiff
      return a.ordinal - b.ordinal
    })

  if (draft.plan.edges.length + relevantEdges.length > 128) {
    return { error: '复制对比分支后将超出画布 128 条连线上限' }
  }

  for (const edge of relevantEdges) {
    const mappedSource = idMap.get(edge.source) ?? edge.source
    const mappedTarget = idMap.get(edge.target)
    if (!mappedTarget) {
      return { error: '对比分支目标节点映射缺失，已中止复制' }
    }
    const link: Link = {
      source: mappedSource,
      sourceHandle: edge.source_port,
      target: mappedTarget,
      targetHandle: edge.target_port,
    }
    const reason = canConnectReason(nextPlan, link, ctx)
    if (reason) {
      return { error: `无法完整复制对比分支连线：${reason}` }
    }
    nextPlan = connect(nextPlan, link)
  }

  const clonedTerminalId = idMap.get(targetNodeId) ?? clonedIds[clonedIds.length - 1] ?? draft.selected
  return {
    originalTerminalId: targetNodeId,
    clonedTerminalId,
    clonedIds,
    draft: {
      ...draft,
      selected: clonedTerminalId,
      plan: nextPlan,
    },
  }
}

export type AlignMode = 'left' | 'center' | 'right' | 'top' | 'middle' | 'bottom'

export function alignNodes(draft: Draft, nodeIds: readonly string[], mode: AlignMode): Draft {
  const targets = nodeIds.filter((id) => draft.plan.nodes.some((n) => n.id === id))
  if (targets.length < 2) return draft
  const coords = targets.map((id) => ({ id, pos: locate(draft.plan, id) }))
  const xs = coords.map((c) => c.pos.x)
  const ys = coords.map((c) => c.pos.y)
  const targetX =
    mode === 'left'
      ? Math.min(...xs)
      : mode === 'right'
        ? Math.max(...xs)
        : Math.round((Math.min(...xs) + Math.max(...xs)) / 2)
  const targetY =
    mode === 'top'
      ? Math.min(...ys)
      : mode === 'bottom'
        ? Math.max(...ys)
        : Math.round((Math.min(...ys) + Math.max(...ys)) / 2)

  const positions: Record<string, unknown> = { ...(draft.plan.positions ?? {}) }
  for (const { id, pos } of coords) {
    if (mode === 'left' || mode === 'center' || mode === 'right') {
      positions[id] = { x: targetX, y: pos.y }
    } else {
      positions[id] = { x: pos.x, y: targetY }
    }
  }
  return { ...draft, plan: { ...draft.plan, positions } }
}

export function distributeNodes(draft: Draft, nodeIds: readonly string[], axis: 'horizontal' | 'vertical'): Draft {
  const targets = nodeIds.filter((id) => draft.plan.nodes.some((n) => n.id === id))
  if (targets.length < 3) return draft
  const coords = targets
    .map((id) => ({ id, pos: locate(draft.plan, id) }))
    .sort((a, b) => (axis === 'horizontal' ? a.pos.x - b.pos.x : a.pos.y - b.pos.y))
  const first = coords[0]
  const last = coords[coords.length - 1]
  if (!first || !last) return draft
  const start = axis === 'horizontal' ? first.pos.x : first.pos.y
  const end = axis === 'horizontal' ? last.pos.x : last.pos.y
  const step = (end - start) / (coords.length - 1)
  const positions: Record<string, unknown> = { ...(draft.plan.positions ?? {}) }
  coords.forEach(({ id, pos }, index) => {
    const value = Math.round(start + step * index)
    positions[id] = axis === 'horizontal' ? { x: value, y: pos.y } : { x: pos.x, y: value }
  })
  return { ...draft, plan: { ...draft.plan, positions } }
}
export function missingPorts(plan: Plan, id: string, spec: Spec) {
  const edges = incoming(plan, id)
  return spec.inputs.filter(
    (p) => p.required && edges.filter((e) => e.target_port === p.name).length < (p.multiple ? 2 : 1),
  )
}
export function missingInputs(plan: Plan, specs: Catalogue): Issue[] {
  return plan.nodes.flatMap((n) => {
    const spec = specs[n.type]
    if (!spec) return [{ node_id: n.id, code: 'invalid_definition' }]
    const issues: Issue[] = missingPorts(plan, n.id, spec).map((p) => ({
      node_id: n.id,
      port: p.name,
      code: p.multiple ? 'union_inputs' : 'required_input',
    }))
    if (!issues.length && isDatabaseInput(n)) issues.push({ node_id: n.id, code: 'pending_database_input' })
    else if (!issues.length && unconfigured(n)) issues.push({ node_id: n.id, code: 'pending_config' })
    if (n.type === 'lookup' && !plan.edges.some((e) => e.source === n.id))
      issues.push({ node_id: n.id, port: spec.primary, code: 'lookup_needs_protection' })
    return issues
  })
}
export function draftIssues(plan: Plan, specs: Catalogue, issues: Issue[]): Issue[] {
  const local = missingInputs(plan, specs)
  const unresolved = new Set(plan.nodes.filter((n) => unconfigured(n) || isDatabaseInput(n)).map((n) => n.id))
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
  const spec = specs[node.type]
  const name = nodeDisplayName(plan, node.id, specs)
  const port = spec?.inputs.find((p) => p.name === issue.port)
  const message = issue.code === 'required_input' && port ? `请连接「${port.label}」端口` : issueMessage(issue)
  return `${name}：${message}`
}
export function validateDraft({ plan, parameters }: Draft, specs?: Catalogue) {
  const integrity = inspectPlanIntegrity(plan, specs)[0]
  if (integrity) return integrity.message
  const issue = specs && missingInputs(plan, specs)[0]
  if (issue) return describeIssue(plan, specs, issue)
  if (plan.nodes.some(isDatabaseInput)) return '请先双击数据库外表节点完成选表，再保存或运行'
  if (plan.nodes.filter(isOrgMatchNode).some((n) => !orgMatchNodeSchema.safeParse(n).success)) {
    return '请检查经办与部门匹配节点配置（仅支持按经办工号或授权部门标识/名称精确匹配，且前缀须为有效列名）。'
  }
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
    if (n.type === 'chart' && n.config.chart_type === 'funnel' && n.config.measures.length !== 1)
      return '漏斗图只能展示一个度量'
    if (n.type === 'chart' && n.config.chart_type === 'scatter' && n.config.measures.length < 2)
      return '散点图至少需要选择两个数值度量'
    if (n.type === 'subflow' && (!n.config.subflow_id || !n.config.steps.length))
      return '请先为子流程节点选择有效的可复用子流程'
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
    if (n.type === 'ml_cluster') {
      const features = n.config.feature_columns
      if (!features.length || new Set(features).size !== features.length) {
        return '聚类特征列至少选择 1 个且不能重复'
      }
      const outCol = n.config.output_column ?? 'cluster_id'
      if (outCol === 'suppressed' || outCol === 'persons') {
        return '聚类输出列名与系统保留字冲突'
      }
    }
    if (n.type === 'ml_supervised') {
      const features = n.config.feature_columns
      if (!features.length || new Set(features).size !== features.length) {
        return '特征列至少选择 1 个且不能重复'
      }
      if (features.includes(n.config.target_column)) {
        return '目标列不能同时出现在特征列中，避免数据泄漏'
      }
      const predCol = n.config.prediction_column ?? 'predicted_value'
      if (predCol === 'suppressed' || predCol === 'persons') {
        return '预测输出列名与系统保留字冲突'
      }
    }
    if (n.type === 'anomaly_detect') {
      const scoreCol = n.config.output_score_column ?? 'anomaly_score'
      const flagCol = n.config.output_flag_column ?? 'is_anomaly'
      if (scoreCol === flagCol) {
        return '异常分值列与异常标记列不能同名'
      }
      if (scoreCol === 'suppressed' || scoreCol === 'persons' || flagCol === 'suppressed' || flagCol === 'persons') {
        return '异常检测输出列名与系统保留字冲突'
      }
    }
    if (n.type === 'ts_forecast') {
      const groupBy = n.config.group_by ?? []
      if (n.config.time_column === n.config.value_column) {
        return '时间周期列与预测数值列不能相同'
      }
      if (groupBy.includes(n.config.time_column) || groupBy.includes(n.config.value_column)) {
        return '分组维度不能包含时间周期列或预测数值列'
      }
    }
    if (n.type === 'association_rules' && n.config.transaction_column === n.config.item_column) {
      return '事务/订单标识列与商品/项标识列不能相同'
    }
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
  invalid_definition: '画布定义格式不正确，请检查节点类型与配置',
  invalid_config: '节点配置或引用列无效，请检查字段设置',
  source_count: '画布至少需要一个数据来源',
  duplicate_node: '画布存在重复节点，请删除多余节点',
  unknown_position: '节点坐标引用了不存在的节点',
  unknown_target: '目标节点不存在，请重新选择',
  endpoint: '连线指向了不存在的节点',
  duplicate_edge: '画布存在重复连线',
  unknown_output: '上游输出端口不存在',
  unknown_input: '目标输入端口不存在',
  port_kind: '连线两端的端口类型不匹配',
  input_occupied: '该输入端口已连接其他节点',
  duplicate_link: '同一对端口不能重复连接',
  cycle: '画布存在循环连线，请断开环路',
  unreachable: '节点未连接到任何数据来源',
  parameters: '运行参数声明或取值无效，请检查参数配置',
  unknown_state: '上游数据结构尚未就绪，请先检查上游配置',
  hidden_display_only: '隐藏明细或受保护结果后只能连接展示节点',
  person_filter_forbidden: '涉人明细禁止筛选或条件分流，请先按主部门保护汇总',
  regroup_forbidden: '涉人数据完成保护汇总后不能再次汇总',
  person_needs_aggregate: '涉人数据必须先按主部门保护汇总，再进行后续分析',
  requires_grouped: '该节点只能连接汇总后的结果',
  pending_database_input: '请双击选择数据库外表',
  person_processing_forbidden: '涉人数据及其汇总结果不能逐行整理',
  text_required: '请选择文本列去除空白',
  unsupported_conversion: '原列类型与目标类型不匹配',
  conversion_failed: '有值无法转换，请检查原列内容和日期格式',
  invalid_fill: '数值列可填零，文本列可填空文本',
  missing_value: '该列存在缺失值，请调整处理方式',
  missing_key: '判重列存在缺失值，请先处理缺失值',
  duplicate_key: '判重列存在重复组合，请检查输入或先去重',
  all_columns_empty: '清理后表内已无任何剩余列，请调高列空值阈值或添加强制保留列',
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
  join_key: '请选择对应输入表中的有效匹配列（或检查多字段附加键与置信度列名）',
  join_type: '左右匹配列类型须一致（时间邻近关联需使用日期/时间或数值列）',
  duplicate_right_key: '右表匹配列不能为空，且在同一部门内必须唯一',
  join_cardinality: '匹配结果行数超出安全上限，请检查右表唯一键、放宽阈值或缩小候选上限',
  join_columns: '输出列过多或重名，请先选列或改名',
  combine_forbidden: '所选数据源缺少跨来源组合授权（combine），无法关联或追加合并',
  code_forbidden: '所选数据源缺少代码分析许可（code），无法执行 SQL 或 Python 节点',
  org_match_employee_denied: '缺少员工读取权限（user:employee:read），无法执行经办工号匹配',
  org_match_department_denied: '缺少部门读取权限（org:department:read），无法执行部门或当前主部门匹配',
  org_match_key: '请选择上游表中的有效文本匹配列',
  org_match_key_type: '匹配列必须为文本类型，禁止转为整型以保留工号前导零',
  org_match_column_conflict: '输出列名与左表已有列冲突（严禁覆盖历史部门等业务列），请修改输出列前缀',
  org_match_ambiguous_department: '不同上级部门下存在同名部门，禁止静默选取；请改用部门 ID/编码或设为「标为待核对」',
  org_match_duplicate_key: '组织查找表存在重复匹配键，禁止展开导致业务表行数倍增',
  regex_input_too_long: '字段文本长度超过正则清洗安全上限，请先截断或调整最大字符长度',
  subflow_depth_exceeded: '子流程嵌套层级超过安全上限，请简化子流程结构',
  subflow_cycle: '子流程存在循环引用，禁止嵌套成环',
  subflow_invalid_step: '子流程内部步骤定义或连线无效，请重新绑定子流程',
  subflow_column_map: '子流程输入列映射引用了不存在的上游列或导致列名冲突',
  ordinal: '请检查输入顺序',
}
export function issueMessage(issue: Issue) {
  return messages[issue.code] ?? '请检查端口或配置'
}
const apiErrorMessages: Partial<Record<ErrorCode, string>> = {
  ANALYSIS_TIMEOUT: '分析超时，请缩小范围或单独预览节点。',
  ANALYSIS_CANCELLED: '分析运行已取消。',
  ANALYSIS_LIMIT: '超出分析资源限制，请减少输入列或缩小计算范围后重试。',
  ANALYSIS_ISOLATION: '无法建立分析隔离执行环境，请联系管理员检查运行环境。',
  ANALYSIS_USER_BUSY: '当前并发运行名额已满，请等待其他运行结束后再试。',
  ANALYSIS_TENANT_BUSY: '租户并发运行名额已满，请稍后再试。',
  OBJECT_VERSION_CONFLICT: '画布或依赖数据集版本已更新，请重新打开后再操作。',
  PERMISSION_DENIED: '当前权限不足，请核对画布和数据集授权。',
  NOT_FOUND: '目标画布、节点或数据集不存在或已删除。',
  RATE_LIMITED: '请求过于频繁，请稍后再试。',
}
/** 优先使用本次 ApiError 的 detail.issues 和稳定错误码，不回退到可能过期的 store issues。 */
export function formatAnalysisActionError(error: unknown, plan?: Plan, specs?: Catalogue): string | undefined {
  if (!error || isGloballyHandledClientError(error)) return undefined
  if (error instanceof ApiError) {
    const parsed = issueList.safeParse(error.detail?.issues)
    const first = parsed.success ? parsed.data[0] : undefined
    if (first) {
      return plan && specs ? describeIssue(plan, specs, first) : issueMessage(first)
    }
    if (error.code === 'OBJECT_VERSION_CONFLICT') {
      const conflictKind = error.detail?.conflict_kind
      if (conflictKind === 'input_version_mismatch') {
        return '上游文件数据集已追加新数据批次，请刷新后使用最新数据重新运行。'
      }
      if (conflictKind === 'dataset_version_mismatch') {
        return '依赖数据集结构或授权版本已更新，请刷新后重新运行。'
      }
    }
    const mapped = apiErrorMessages[error.code]
    if (mapped) return mapped
    if (error.response.message.trim()) return error.response.message
    return '操作未完成，请检查配置后重试。'
  }
  return error instanceof Error && error.message ? error.message : '操作未完成，请稍后重试。'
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
  const visiting = new Set<string>()
  function infer(key: string, channel?: string): Structure {
    const node = plan.nodes.find((n) => n.id === key)
    const excelColumns = node?.type === 'excel' ? excelColumnsOf(node) : undefined
    const dataset =
      node?.type === 'dataset' ? datasets.find((d) => d.id === node.config.dataset_id) : !key ? datasets[0] : undefined
    const person = !!dataset?.person_related
    const empty: Structure = excelColumns
      ? {
          columns: Object.keys(excelColumns),
          dimensions: Object.entries(excelColumns)
            .filter(([, kind]) => kind === 'dimension')
            .map(([col]) => col),
          measures: Object.entries(excelColumns)
            .filter(([, kind]) => kind === 'measure')
            .map(([col]) => col),
          personal: false,
          personRelated: false,
          grouped: false,
          lookupPending: false,
          owned: true,
        }
      : {
          columns: Object.keys(dataset?.columns ?? {}),
          dimensions: dataset?.group_by ?? [],
          measures: [],
          personal: person,
          personRelated: person,
          grouped: false,
          lookupPending: false,
          owned: !!dataset,
        }
    if (!excelColumns) empty.measures = empty.columns.filter((k) => !empty.dimensions.includes(k))
    if (!node) return empty
    const spec = specs[node.type]
    if (!spec) return empty
    const addr = address(key, channel ?? spec.primary)
    const cached = memo.get(addr)
    if (cached) return cached
    if (visiting.has(addr)) return empty
    visiting.add(addr)
    const edges = incoming(plan, key)
    const inputs = edges.map((e) => infer(e.source, e.source_port))
    visiting.delete(addr)
    const first = inputs[0] ?? empty
    let { columns, dimensions } = first
    const personRelated = first.personRelated || inputs.some((i) => i.personRelated)
    const grouped =
      node.type === 'ts_forecast' || node.type === 'association_rules'
        ? true
        : spec.privacy === 'protect'
          ? spec.transform !== 'python' || personRelated
          : first.grouped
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
    if (!result && isOrgMatchNode(node)) {
      const added = orgMatchOutputColumns(node.config).map((c) => c.name)
      columns = [...columns, ...added]
      dimensions = [...dimensions, ...added]
    }
    if (
      !result &&
      node.type === 'convert_type' &&
      node.config.target === 'text' &&
      first.measures.includes(node.config.column)
    ) {
      dimensions = [...dimensions, node.config.column]
    }
    if (!result && node.type === 'clean') {
      const outCol =
        node.config.output_column?.trim() ||
        (node.config.action === 'outlier_flag' && node.config.column ? `${node.config.column}_is_outlier` : '')
      if (outCol && !columns.includes(outCol)) {
        columns = [...columns, outCol]
        dimensions = [...dimensions, outCol]
      }
    }
    if (!result && node.type === 'standardize') {
      const outCol = node.config.output_column?.trim()
      if (outCol && !columns.includes(outCol)) {
        columns = [...columns, outCol]
        dimensions = [...dimensions, outCol]
      }
      if (node.config.include_confidence && node.config.column) {
        for (const extra of [`${node.config.column}_confidence`, `${node.config.column}_candidates`]) {
          if (!columns.includes(extra)) {
            columns = [...columns, extra]
            if (extra.endsWith('_candidates')) dimensions = [...dimensions, extra]
          }
        }
      }
    }
    if (!result && node.type === 'window_stats') {
      const outCol = node.config.output_column?.trim() || `${node.config.value_column}_${node.config.metric}`
      if (outCol && !columns.includes(outCol)) {
        columns = [...columns, outCol]
      }
    }
    if (!result && node.type === 'ml_cluster') {
      const outCol = node.config.output_column?.trim() || 'cluster_id'
      const distCol = outCol === 'cluster_id' ? 'centroid_distance' : `${outCol}_centroid_distance`
      if (!columns.includes(outCol)) {
        columns = [...columns, outCol]
        dimensions = [...dimensions, outCol]
      }
      if (!columns.includes(distCol)) {
        columns = [...columns, distCol]
      }
    }
    if (!result && node.type === 'ml_supervised') {
      const predCol = node.config.prediction_column?.trim() || 'predicted_value'
      const auxCol =
        node.config.task_kind === 'regression'
          ? predCol === 'predicted_value'
            ? 'residual'
            : `${predCol}_residual`
          : predCol === 'predicted_value'
            ? 'predicted_probability'
            : `${predCol}_probability`
      for (const extra of [predCol, auxCol]) {
        if (!columns.includes(extra)) {
          columns = [...columns, extra]
        }
      }
    }
    if (!result && node.type === 'anomaly_detect') {
      const scoreCol = node.config.output_score_column?.trim() || 'anomaly_score'
      const flagCol = node.config.output_flag_column?.trim() || 'is_anomaly'
      if (!columns.includes(scoreCol)) {
        columns = [...columns, scoreCol]
      }
      if (!columns.includes(flagCol)) {
        columns = [...columns, flagCol]
        dimensions = [...dimensions, flagCol]
      }
    }
    if (!result && node.type === 'ts_forecast') {
      const groupCols = node.config.group_by ?? []
      const tCol = node.config.time_column
      const vCol = node.config.value_column
      if (tCol && vCol) {
        dimensions = [...groupCols, tCol, 'record_kind']
        columns = [...groupCols, tCol, vCol, 'record_kind', 'forecast_lower', 'forecast_upper']
      }
    }
    if (!result && node.type === 'association_rules') {
      dimensions = ['antecedent', 'consequent']
      columns = ['antecedent', 'consequent', 'support', 'confidence', 'lift', 'pair_count']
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
export interface PortRunSnapshot {
  runId: string
  canvasId?: string
  canvasVersion?: number
  candidate: boolean
  parameters: RunParameters
  parametersSignature: string
}
export type PortRunSnapshots = Record<string, PortRunSnapshot | undefined>
interface Run {
  id: string
  candidate: boolean
  started: number
  canvasId?: string
  canvasVersion?: number
  parameters: RunParameters
  parametersSignature: string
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

export interface PendingDraft {
  draft: DraftContent | null
  revision: string | null
  conflict: boolean
  unavailable: boolean
}

function omitRunPorts<T>(record: Record<string, T | undefined>, ports: Run['ports']): Record<string, T | undefined> {
  const next: Record<string, T | undefined> = {}
  for (const [key, value] of Object.entries(record)) {
    if (!ports.has(key)) next[key] = value
  }
  return next
}

function mergePortRunSnapshots(run: Run, portRuns: PortRunSnapshots, ports: PortResult[]): PortRunSnapshots {
  const next: PortRunSnapshots = { ...portRuns }
  const snapshot: PortRunSnapshot = {
    runId: run.id,
    canvasId: run.canvasId,
    canvasVersion: run.canvasVersion,
    candidate: run.candidate,
    parameters: cloneRunParameters(run.parameters),
    parametersSignature: run.parametersSignature,
  }
  for (const result of ports) {
    const key = address(result.node_id, result.port)
    if (!run.ports.has(key)) continue
    next[key] = snapshot
  }
  return next
}

function runNodeIds(ports: Run['ports']): Set<string> {
  const ids = new Set<string>()
  for (const key of ports.keys()) {
    const index = key.indexOf(':')
    ids.add(index >= 0 ? key.slice(0, index) : key)
  }
  return ids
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
  /** 个人私有草稿隔离态：打开旧个人草稿或点击恢复个人草稿时暂停实时协同，经用户主动选择后才加入共享 */
  privateDraftIsolated: boolean
  draftError: string
  draftConflictError: boolean
  draftCorrupted: string
  pendingDraft?: PendingDraft
  conflict: boolean
  validationError: string
  sqlPending?: string[]
  current: Draft
  past: Draft[]
  future: Draft[]
  saved?: CanvasItem
  schema: Results
  results: Results
  portRuns: PortRunSnapshots
  stale: Set<string>
  run?: Run
  beginRun: (
    id: string,
    ports: Run['ports'],
    candidate: boolean,
    meta?: { canvasId?: string; canvasVersion?: number; parameters?: RunParameters },
  ) => void
  mergePort: MergePort
  finishRun: (status: RunStatus, ports: PortResult[]) => void
  stopRun: (id: string, state: 'failed' | 'cancelled', nodes?: NodeStatus[]) => void
  clearRun: () => void
  inputEdge?: string
  inspectInput: (edge: string) => void
  issues: Issue[]
  select: (id: string, port?: string) => void
  edit: (draft: Draft, proposalId?: string, options?: { mergeHistory?: boolean }) => void
  applyRemoteDraft: (incoming: { plan: Plan; parameters: Parameter[] }) => void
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
      pendingDraft: undefined,
      inputEdge: current.selected === s.current.selected ? s.inputEdge : undefined,
      revision: crypto.randomUUID(),
    }
  const unchanged = new Set<string>()
  const signature = (draft: Draft, id: string) => {
    const path = safeAncestors(draft.plan, id)
    return JSON.stringify(
      [
        executionFingerprint(draft.plan, id, s.results, s.schema),
        draft.parameters.filter((p) => usesParameter(path, p.name)),
      ],
      canonical,
    )
  }
  for (const { id } of next.nodes) {
    if (previous.nodes.some((n) => n.id === id) && signature(current, id) === signature(s.current, id))
      unchanged.add(id)
  }
  const schema = Object.fromEntries(Object.entries(s.schema).filter(([, r]) => r && unchanged.has(r.node_id)))
  const results: Results = {}
  const portRuns: PortRunSnapshots = {}
  const stale = new Set([...s.stale].filter((id) => next.nodes.some((n) => n.id === id)))
  for (const [key, result] of Object.entries(s.results)) {
    if (!result) continue
    // 整图凭据不能随撤销、重做复活，独立分支仍可查看本次运行的行。
    if (unchanged.has(result.node_id) && s.run?.state !== 'running') {
      results[key] = { ...result, evidence: null }
      if (s.portRuns[key]) portRuns[key] = s.portRuns[key]
    } else if (next.nodes.some((n) => n.id === result.node_id)) stale.add(result.node_id)
  }
  return {
    current,
    pendingDraft: undefined,
    inputEdge: undefined,
    schema,
    sqlPending: undefined,
    issues: [],
    results,
    portRuns,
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
    draftConflictError: false,
    draftCorrupted: '',
    pendingDraft: undefined,
    validationError: '',
    conflict: false,
    draftReady: false,
    draftUnavailable: false,
    privateDraftIsolated: false,
    past: [],
    future: [],
    schema: {},
    results: {},
    portRuns: {},
    stale: new Set(),
    issues: [],
    beginRun: (id, ports, candidate, meta) => {
      set((s) => {
        const touched = runNodeIds(ports)
        const parameters = cloneRunParameters(meta?.parameters)
        return {
          run: {
            id,
            ports,
            candidate,
            canvasId: meta?.canvasId,
            canvasVersion: meta?.canvasVersion,
            parameters,
            parametersSignature: serializeRunParameters(parameters),
            started: Date.now(),
            state: 'running',
            nodes: [],
          },
          results: omitRunPorts(s.results, ports),
          portRuns: omitRunPorts(s.portRuns, ports),
          stale: new Set([...s.stale].filter((nid) => !touched.has(nid))),
        }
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
            results: omitRunPorts(s.results, run.ports),
            portRuns: omitRunPorts(s.portRuns, run.ports),
            run: { ...run, nodes: status.nodes, state: status.state === 'cancelled' ? 'cancelled' : 'failed' },
          }
        return {
          results: mergeResults(run, s.results, ports, true),
          portRuns: mergePortRunSnapshots(run, s.portRuns, ports),
          run: { ...run, nodes: status.nodes, state: 'succeeded' },
        }
      })
    },
    stopRun: (id, state, nodes = []) => {
      set((s) =>
        s.run?.id === id && s.run.state === 'running'
          ? {
              results: omitRunPorts(s.results, s.run.ports),
              portRuns: omitRunPorts(s.portRuns, s.run.ports),
              run: { ...s.run, state, nodes },
            }
          : s,
      )
    },
    clearRun: () => {
      set({ run: undefined, results: {}, portRuns: {}, stale: new Set() })
    },
    inspectInput: (inputEdge) => {
      set({ inputEdge })
    },
    select: (id, port) => {
      set((s) => ({ inputEdge: undefined, current: { ...s.current, selected: id, port } }))
    },
    edit: (current, proposalId, options) => {
      set((s) => ({
        ...invalidate(s, current),
        proposalId,
        past: options?.mergeHistory && s.past.length > 0 ? s.past : [...s.past.slice(-49), s.current],
        future: [],
      }))
    },
    applyRemoteDraft: (incoming) => {
      set((s) => {
        const prev = s.current
        const prevPlan = prev.plan
        const nextPlan = incoming.plan
        const sameTopology =
          JSON.stringify([prevPlan.nodes, prevPlan.edges, prev.parameters], canonical) ===
          JSON.stringify([nextPlan.nodes, nextPlan.edges, incoming.parameters], canonical)
        const preservedSelected = nextPlan.nodes.some((n) => n.id === prev.selected)
          ? prev.selected
          : (nextPlan.nodes.at(-1)?.id ?? '')
        const preservedPort = preservedSelected === prev.selected ? prev.port : undefined
        const nextGroups = nextPlan.groups ?? []
        const prevGroups = prevPlan.groups ?? []
        const sameGroups =
          nextGroups.length === 0 && prevGroups.length === 0
            ? true
            : JSON.stringify(prevGroups, canonical) === JSON.stringify(nextGroups, canonical)
        const nextDraft: Draft = sameTopology
          ? {
              plan: {
                ...prevPlan,
                positions: nextPlan.positions,
                ...(sameGroups ? {} : { groups: nextGroups }),
              },
              parameters: prev.parameters,
              selected: preservedSelected,
              port: preservedPort,
            }
          : {
              plan: nextPlan,
              parameters: incoming.parameters,
              selected: preservedSelected,
              port: preservedPort,
            }
        return invalidate(s, nextDraft)
      })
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
          draftConflictError: false,
          draftCorrupted: '',
          pendingDraft: undefined,
          privateDraftIsolated: false,
          ...(keepHistory ? {} : { past: [], future: [] }),
          schema: {},
          sqlPending: undefined,
          results: {},
          portRuns: {},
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
