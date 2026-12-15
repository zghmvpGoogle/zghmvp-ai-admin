import type { DatasetItem, DatasetModelAccessLevel, Plan, ProposalBase, ProposalReview } from '@/api/generated/model'
import { excelSourceColumns, hasPureFileSources } from './assistant'
import { contentOf } from './drafts'
import { canonical, inspectPlanIntegrity, isDatabaseInput, type createWorkspace, type Draft } from './model'
import type { Catalogue } from './schema'

export interface FieldBindingSummary {
  source_node_id?: string | null
  dataset_id?: string | null
  source_kind: 'excel' | 'file' | 'external' | 'employees' | 'departments'
  port: string
  field_id: string
  column: string
  label: string
  role: 'dimension' | 'measure'
  usage: string
}

export interface FactCitationSummary {
  node_code: string
  source: string
  group_label: string
  metric_label: string
  operation: string
  value: string
  numerator?: string | null
  denominator?: string | null
  unit?: string | null
  scope_kind?: 'full' | 'sample'
  sample_limitation?: string | null
}

/** 兼容纯文件画布（dataset_id 可为空并绑定 source_node_id）与授权库表的统一提案基线。 */
export type CollaborativeProposalBase = Omit<ProposalBase, 'dataset_id'> & {
  dataset_id?: string | null
  source_node_id?: string | null
}

/** 扩展服务端返回的可核查元信息、上游失效状态与模型访问档位。 */
export type CollaborativeProposalReview = ProposalReview & {
  stale?: boolean
  stale_reason?: string | null
  plan_revision?: string | null
  source_versions?: Record<string, number>
  effective_model_access_level?: DatasetModelAccessLevel | null
  used_model_id?: string | null
  field_bindings?: FieldBindingSummary[]
  fact_citations?: FactCitationSummary[]
}

export interface ProposalEditor {
  store: ReturnType<typeof createWorkspace>
  specs: Catalogue
  datasets: DatasetItem[]
  dataset?: DatasetItem
  blocked: boolean
  flush: () => Promise<string | null>
}

export interface Alternative {
  draft: Draft
  dataset?: DatasetItem
  proposalId: string
}

function anchorPort(current: Draft, editor: ProposalEditor): ProposalBase['anchor_port'] | undefined {
  const selected = current.plan.nodes.find((n) => n.id === current.selected)
  if (!selected) return undefined
  const outputs = editor.specs[selected.type]?.outputs ?? []
  const port = current.port ?? outputs[0]?.name
  if (port && outputs.some((p) => p.name === port)) return port as ProposalBase['anchor_port']
  throw new Error('当前端口不可用')
}

export function captureSourceVersions(editor: ProposalEditor, base: CollaborativeProposalBase): Record<string, number> {
  const result: Record<string, number> = {}
  const datasetMap = new Map(editor.datasets.map((d) => [d.id, d]))
  const versions =
    base.initial_version != null && base.dataset_id
      ? { [base.dataset_id]: base.initial_version }
      : base.draft.dataset_versions
  for (const [id, version] of Object.entries(versions)) {
    result[`dataset:${id}`] = version
    const ds = datasetMap.get(id)
    if (ds?.input_version != null) {
      result[`file_input:${id}`] = ds.input_version
    }
  }
  return result
}

export async function captureBase(
  editor: ProposalEditor,
  dataset?: DatasetItem,
  turnId: string = crypto.randomUUID(),
): Promise<CollaborativeProposalBase> {
  const { current, saved, workspaceId, revision } = editor.store.getState()
  if (current.plan.nodes.some(isDatabaseInput)) {
    throw new Error('请先双击完成数据库外表选表，再发起 AI 改动提案')
  }
  const integrity = inspectPlanIntegrity(current.plan, editor.specs)[0]
  if (integrity) {
    throw new Error(integrity.message)
  }
  const draftRevision = await editor.flush()
  if (editor.store.getState().revision !== revision) throw new Error('草稿已变化')

  if (!dataset) {
    if (!hasPureFileSources(current.plan)) {
      throw new Error('请先选择授权数据集或完成本地文件列结构预检')
    }
    const excelSource = excelSourceColumns(current.plan, current.selected)
    if (!excelSource) {
      throw new Error('当前本地文件节点尚未配置可用列结构')
    }
    return {
      dataset_id: null,
      source_node_id: excelSource.nodeId,
      initial_version: undefined,
      workspace_id: workspaceId,
      turn_id: turnId,
      revision,
      draft_revision: draftRevision,
      anchor: current.selected || excelSource.nodeId,
      anchor_port: anchorPort(current, editor) ?? 'output',
      draft: contentOf(current, {}, saved),
    }
  }

  return {
    dataset_id: dataset.id,
    source_node_id: undefined,
    initial_version: current.plan.nodes.length ? undefined : dataset.version,
    workspace_id: workspaceId,
    turn_id: turnId,
    revision,
    draft_revision: draftRevision,
    anchor: current.selected || undefined,
    anchor_port: anchorPort(current, editor),
    draft: contentOf(current, Object.fromEntries(editor.datasets.map((d) => [d.id, d.version])), saved),
  }
}

function extractExcelColumns(config: unknown): Record<string, string> {
  if (!config || typeof config !== 'object' || !('columns' in config)) return {}
  const cols = (config as { columns?: unknown }).columns
  if (!cols || typeof cols !== 'object') return {}
  return Object.fromEntries(
    Object.entries(cols as Record<string, unknown>).filter(
      (entry): entry is [string, string] => typeof entry[1] === 'string',
    ),
  )
}

function excelSchemaSignature(plan: { nodes: ReadonlyArray<{ id: string; type: string; config?: unknown }> }): string {
  const entries = plan.nodes
    .filter((n) => n.type === 'excel')
    .map((n) => [n.id, extractExcelColumns(n.config)] as const)
    .sort(([a], [b]) => a.localeCompare(b))
  return JSON.stringify(entries, canonical)
}

export function getProposalStaleReason(
  editor: ProposalEditor,
  base: CollaborativeProposalBase,
  capturedSourceVersions?: Record<string, number>,
): string | null {
  const state = editor.store.getState()
  if (state.workspaceId !== base.workspace_id) {
    return '已切换画布工作区，旧提案已过期，请重新生成。'
  }
  if (state.saved?.id !== base.draft.canvas_id || state.saved?.version !== base.draft.version) {
    return '上游画布正式版本已变更，提案已过期，请重新生成。'
  }
  if (state.revision !== base.revision) {
    return '上游画布草稿或字段已变更，提案已过期，请重新生成。'
  }
  if (
    base.initial_version != null &&
    base.dataset_id &&
    !editor.datasets.some((d) => d.id === base.dataset_id && d.version === base.initial_version)
  ) {
    return '所选数据集版本或权限已变更，提案已过期，请重新生成。'
  }
  for (const [id, version] of Object.entries(base.draft.dataset_versions)) {
    const ds = editor.datasets.find((d) => d.id === id)
    if (!ds || ds.version !== version) {
      return '上游数据集版本或授权已变更，提案已过期，请重新生成。'
    }
    const expectedInputVersion = capturedSourceVersions?.[`file_input:${id}`]
    if (expectedInputVersion != null && ds.input_version !== expectedInputVersion) {
      return '上游持久文件输入批次版本已变更，提案已过期，请重新生成。'
    }
  }
  if (excelSchemaSignature(state.current.plan) !== excelSchemaSignature(base.draft.definition)) {
    return '上游本地文件字段结构已变更，提案已过期，请重新生成。'
  }
  return null
}

export function isCurrent(
  editor: ProposalEditor,
  base: CollaborativeProposalBase,
  capturedSourceVersions?: Record<string, number>,
) {
  return getProposalStaleReason(editor, base, capturedSourceVersions) === null
}

// 收到服务端结果后同步复核，重复事件、撤销后迟到的响应或已过期提案均不能再压栈。
export function applyReviewed(
  editor: ProposalEditor,
  base: CollaborativeProposalBase,
  review: CollaborativeProposalReview,
  capturedSourceVersions?: Record<string, number>,
) {
  if (
    review.state !== 'accepted' ||
    review.stale ||
    !review.candidate ||
    editor.blocked ||
    !isCurrent(editor, base, capturedSourceVersions)
  ) {
    return false
  }
  const state = editor.store.getState()
  if (state.conflict || state.draftError || !state.draftReady) return false
  const plan = review.candidate
  const diff = difference(state.current.plan, plan)
  if (!diff.nodes.size && !diff.edges.size) return false
  const current: Draft = { plan, parameters: state.current.parameters, selected: plan.nodes.at(-1)?.id ?? '' }
  state.edit(current, review.proposal_id)
  return true
}

export type Change = '新增' | '修改' | '删除'
function compare<T extends { id: string }>(before: T[], after: T[]) {
  const changes = new Map<string, Change>()
  const all = [...after]
  for (const item of before) {
    const next = after.find((n) => n.id === item.id)
    if (!next) {
      changes.set(item.id, '删除')
      all.push(item)
    } else if (JSON.stringify(item, canonical) !== JSON.stringify(next, canonical)) changes.set(item.id, '修改')
  }
  for (const item of after) if (!before.some((n) => n.id === item.id)) changes.set(item.id, '新增')
  return { changes, all }
}

export function difference(before: Plan, after: Plan) {
  const nodes = compare(before.nodes, after.nodes)
  const edges = compare(before.edges, after.edges)
  return {
    nodes: nodes.changes,
    edges: edges.changes,
    plan: { ...after, nodes: nodes.all, edges: edges.all, positions: { ...before.positions, ...after.positions } },
  }
}
