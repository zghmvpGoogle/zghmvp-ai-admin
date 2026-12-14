import type { DatasetItem, Plan, ProposalBase, ProposalReview } from '@/api/generated/model'
import { contentOf } from './drafts'
import { canonical, inspectPlanIntegrity, isDatabaseInput, type createWorkspace, type Draft } from './model'
import type { Catalogue } from './schema'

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
  dataset: DatasetItem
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

export async function captureBase(
  editor: ProposalEditor,
  dataset: DatasetItem,
  turnId: string = crypto.randomUUID(),
): Promise<ProposalBase> {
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
  return {
    dataset_id: dataset.id,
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

export function isCurrent(editor: ProposalEditor, base: ProposalBase) {
  const state = editor.store.getState()
  return (
    state.workspaceId === base.workspace_id &&
    state.revision === base.revision &&
    state.saved?.id === base.draft.canvas_id &&
    state.saved?.version === base.draft.version &&
    (base.initial_version == null ||
      editor.datasets.some((d) => d.id === base.dataset_id && d.version === base.initial_version)) &&
    Object.entries(base.draft.dataset_versions).every(([id, version]) =>
      editor.datasets.some((d) => d.id === id && d.version === version),
    )
  )
}

// 收到服务端结果后同步复核，重复事件、撤销后迟到的响应均不能再压栈。
export function applyReviewed(editor: ProposalEditor, base: ProposalBase, review: ProposalReview) {
  if (review.state !== 'accepted' || !review.candidate || editor.blocked || !isCurrent(editor, base)) return false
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
