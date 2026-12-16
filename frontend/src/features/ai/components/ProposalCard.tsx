import { Button } from '@heroui/react'
import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { useStore } from 'zustand'
import type { DatasetModelAccessLevel, Plan, ProposalRequestAction } from '@/api/generated/model'
import { reviewAnalysisProposal } from '@/api/generated/react-query/analysis/analysis'
import { hasPureFileSources, modelAccessLevelLabel } from '@/features/canvas/assistant'
import {
  applyReviewed,
  captureBase,
  difference,
  getProposalStaleReason,
  isCurrent,
  type CollaborativeProposalBase,
  type CollaborativeProposalReview,
  type FieldBindingSummary,
  type ProposalEditor,
} from '@/features/canvas/proposal'
import { canonical, nodeDisplayName } from '@/features/canvas/model'
import { formatNumber } from '@/lib/format'
import { analysisBinding } from '@/features/ai/analysis-context'

export interface Ticket {
  conversation: string
  base: CollaborativeProposalBase
  decision: string
  cancelled?: boolean
  capturedSourceVersions?: Record<string, number>
  effectiveModelAccessLevel?: DatasetModelAccessLevel | null
  usedModelId?: string | null
  fieldBindings?: FieldBindingSummary[]
}

const SOURCE_KIND_LABELS: Record<FieldBindingSummary['source_kind'], string> = {
  excel: '本地文件',
  file: '持久文件',
  derived: '派生数据集',
  external: '外部库表',
  employees: '员工视图',
  departments: '部门视图',
}

const USAGE_LABELS: Record<string, string> = {
  group_by: '分组维度',
  measure: '汇总度量',
  axis: '图表横轴',
  join_key: '关联键',
  filter: '筛选列',
  deduplicate: '去重键',
  org_match: '经办匹配列',
  sort: '排序列',
  select: '输出列',
  code_input: '代码输入',
}

function display(value: unknown): string {
  if (value === undefined) return '未设置'
  if (value === null) return '空值'
  if (typeof value === 'boolean') return value ? '是' : '否'
  if (typeof value === 'number') return formatNumber(value)
  if (Array.isArray(value)) return value.map(display).join('、') || '无'
  if (typeof value === 'object') {
    const names: Record<string, string> = { op: '运算', column: '列', alias: '输出列名' }
    return Object.entries(value)
      .filter(([, v]) => v !== null)
      .map(([k, v]) => `${names[k] ?? k} ${display(v)}`)
      .join('，')
  }
  if (typeof value !== 'string') throw new Error('字段值类型不支持')
  const labels: Record<string, string> = {
    distinct_person: '去重人数',
    count: '计数',
    sum: '合计',
    avg: '平均值',
    eq: '等于',
    ne: '不等于',
    gt: '大于',
    ge: '大于等于',
    lt: '小于',
    le: '小于等于',
    department_name: '部门名称',
    output: '输出',
    main: '输入',
    matched: '匹配',
    unmatched: '未匹配',
  }
  return Object.hasOwn(labels, value) ? (labels[value] ?? value) : value
}

function Changes({ editor, base, plan }: { editor: ProposalEditor; base: CollaborativeProposalBase; plan: Plan }) {
  const before = base.draft.definition as Plan
  const diff = difference(before, plan)
  const label = (id: string) => nodeDisplayName(diff.plan, id, editor.specs)
  const portLabel = (nodeId: string, portName: string, side: 'outputs' | 'inputs') => {
    const item = diff.plan.nodes.find((n) => n.id === nodeId)
    const spec = item ? editor.specs[item.type] : undefined
    return spec?.[side].find((p) => p.name === portName)?.label ?? display(portName)
  }
  return (
    <ul className="flex flex-col gap-1 break-words">
      {diff.plan.nodes.map((n) => {
        const change = diff.nodes.get(n.id)
        if (!change) return null
        const old: Record<string, unknown> = { ...before.nodes.find((b) => b.id === n.id)?.config }
        const next: Record<string, unknown> = { ...plan.nodes.find((b) => b.id === n.id)?.config }
        if (n.type === 'sql' || n.type === 'python' || n.type === 'formula') {
          const key = n.type === 'sql' ? 'sql' : n.type === 'python' ? 'code' : 'expression'
          if (old[key] === next[key] && old.code_source === next.code_source) return null
          return (
            <li key={n.id} className="grid min-w-0 gap-1">
              <strong>
                {change} · {label(n.id)} · AI 起草·待确认
              </strong>
              {old[key] != null && (
                <pre className="max-h-48 overflow-auto rounded-md bg-surface-secondary p-2 wrap-anywhere whitespace-pre-wrap">
                  原文{'\n'}
                  {display(old[key])}
                </pre>
              )}
              <pre className="max-h-48 overflow-auto rounded-md bg-accent-soft p-2 wrap-anywhere whitespace-pre-wrap text-accent-soft-foreground">
                候选{'\n'}
                {display(next[key])}
              </pre>
            </li>
          )
        }
        const fields = editor.specs[n.type]?.form.properties ?? {}
        return (
          <li key={n.id}>
            <strong>
              {change} · {label(n.id)}
            </strong>
            {Object.entries(fields).map(([key, field]) => {
              if (JSON.stringify({ [key]: old[key] }, canonical) === JSON.stringify({ [key]: next[key] }, canonical))
                return null
              const render = (value: unknown) =>
                key === 'dataset_id' && value
                  ? editor.datasets.find((d) => d.id === value)?.name
                  : (field['x-labels']?.[String(value)] ?? display(value))
              return (
                <p className="pl-2 text-muted" key={key}>
                  {field.title} · {render(old[key])} → {render(next[key])}
                </p>
              )
            })}
          </li>
        )
      })}
      {diff.plan.edges.map(
        (e) =>
          diff.edges.has(e.id) && (
            <li key={e.id}>
              {diff.edges.get(e.id)}连线 · {label(e.source)}（{portLabel(e.source, e.source_port, 'outputs')}）→{' '}
              {label(e.target)}（{portLabel(e.target, e.target_port, 'inputs')}）
            </li>
          ),
      )}
    </ul>
  )
}

async function decide(
  ticket: Ticket,
  action: ProposalRequestAction,
  proposalId?: string,
  signal?: AbortSignal,
): Promise<CollaborativeProposalReview> {
  const result = await reviewAnalysisProposal(
    ticket.conversation,
    {
      action,
      base: ticket.base,
      proposal_id: proposalId,
      decision_id: action === 'inspect' ? undefined : ticket.decision,
    },
    { signal },
  )
  if (result.status !== 200) throw new Error('提案不可用')
  return result.data
}

export class ProposalReceiptRejectedError extends Error {
  readonly review: CollaborativeProposalReview

  constructor(review: CollaborativeProposalReview) {
    super(
      review.stale_reason ??
        (review.state === 'expired'
          ? '提案已超过有效期，未确认为有效应用，请重新生成。'
          : '确认回执被拒绝：上游授权、字段或模型访问策略已变更，旧提案已失效，请重新生成。'),
    )
    this.name = 'ProposalReceiptRejectedError'
    this.review = review
  }
}

export interface PendingNodeProposal {
  proposalId: string
  verify?: (signal?: AbortSignal) => Promise<{ valid: boolean; reason?: string }>
  confirm: () => Promise<void>
  cancel: () => Promise<void>
}

export interface NodeTarget {
  apply: (node: Plan['nodes'][number], proposal: string, pending?: PendingNodeProposal) => void
  acknowledged: () => void
}

export function ProposalCard({
  ticket,
  editor,
  nodeTarget,
}: {
  ticket: Ticket
  editor: ProposalEditor
  nodeTarget?: NodeTarget
}) {
  const { base } = ticket
  const [review, setReview] = useState<CollaborativeProposalReview>()
  const [busy, setBusy] = useState(false)
  const [failed, setFailed] = useState(false)
  const [retry, reload] = useState(0)
  const [applied, setApplied] = useState(false)
  const [staged, setStaged] = useState(false)
  const appliedRevisionRef = useRef<string | undefined>(undefined)
  const editorRef = useRef(editor)
  useLayoutEffect(() => {
    editorRef.current = editor
  }, [editor])
  const controller = useRef(new AbortController())
  // 订阅画布 revision、saved 与 current，确保上游变更时立即把旧提案标为已过期。
  const { comparison, branch, proposalId, current: currentDraft } = useStore(editor.store)
  const dataset = base.dataset_id ? editor.datasets.find((d) => d.id === base.dataset_id) : undefined
  const isPureFileProposal = !base.dataset_id
  const hasValidSource = isPureFileProposal ? hasPureFileSources(currentDraft.plan) : Boolean(dataset)
  const effectiveSourceVersions = review?.source_versions ?? ticket.capturedSourceVersions
  const localStaleReason = getProposalStaleReason(editor, base, effectiveSourceVersions)
  const current = localStaleReason === null

  useEffect(() => {
    const request = new AbortController()
    controller.current = request
    void decide(ticket, 'inspect', undefined, request.signal)
      .then(async (result) => {
        if (request.signal.aborted) return
        if (ticket.cancelled) {
          await decide(ticket, 'cancel', result.proposal_id, request.signal)
          return
        }
        setReview(result)
      })
      .catch(() => {
        if (!request.signal.aborted) setFailed(true)
      })
    return () => {
      request.abort()
    }
  }, [ticket, retry])

  if (ticket.cancelled) return null
  if (!review)
    return failed ? (
      <Button
        size="sm"
        variant="outline"
        onPress={() => {
          setFailed(false)
          reload((n) => n + 1)
        }}
      >
        重新读取提案
      </Button>
    ) : (
      <p role="status">正在核对提案…</p>
    )

  const { state, proposal_id: id, candidate } = review
  const isStaleState = state === 'conflict' || state === 'expired' || Boolean(review.stale)
  const accessLevel = isStaleState ? null : (review.effective_model_access_level ?? ticket.effectiveModelAccessLevel)
  const fieldBindings = isStaleState
    ? []
    : review.field_bindings?.length
      ? review.field_bindings
      : (ticket.fieldBindings ?? [])

  if (state === 'applied_local')
    return (
      <div className="flex flex-wrap items-center gap-2 rounded-lg border border-separator bg-surface p-2.5 text-xs">
        <p role="status">
          {proposalId === id ? '已应用到工作副本（未覆盖正式版），保存画布需另行确认。' : '已撤销或继续编辑。'}
        </p>
        {!nodeTarget && proposalId === id && (
          <Button
            size="sm"
            variant="outline"
            isDisabled={editor.blocked || !!comparison}
            onPress={() => {
              const latestState = editor.store.getState()
              if (latestState.proposalId === id && !latestState.comparison) latestState.undo()
            }}
          >
            撤销本次提案
          </Button>
        )}
      </div>
    )
  if (state === 'rejected' || state === 'cancelled') return <p>已放弃提案。</p>
  if (state === 'expired')
    return (
      <section
        aria-label="已过期提案"
        role="alert"
        className="flex flex-col gap-1.5 rounded-lg border border-separator bg-warning-soft p-3 text-xs leading-relaxed text-warning-soft-foreground"
      >
        <p className="font-semibold">提案已过期，请重新提问。</p>
        {review.stale_reason && <p>{review.stale_reason}</p>}
      </section>
    )

  async function act(action: 'accept' | 'reject' | 'applied_local') {
    if (busy) return
    if (action === 'accept' && (!isCurrent(editor, base, effectiveSourceVersions) || review?.stale)) {
      return
    }
    setBusy(true)
    setFailed(false)
    const signal = controller.current.signal
    try {
      const decision =
        action === 'accept' && !nodeTarget && (dataset || isPureFileProposal)
          ? { ...ticket, base: await captureBase(editor, dataset, base.turn_id) }
          : ticket
      signal.throwIfAborted()
      let result = await decide(decision, action, id, signal)
      signal.throwIfAborted()
      if (result.state === 'accepted' && action === 'accept') {
        const latest = analysisBinding.getState().editor
        if (nodeTarget) {
          const node = result.candidate?.nodes.find((n) => n.id === base.anchor)
          if (
            !node ||
            !latest ||
            latest.store !== editor.store ||
            !isCurrent(editor, base, effectiveSourceVersions) ||
            editor.blocked
          ) {
            setReview(await decide(ticket, 'cancel', id, signal))
            return
          }
          // 节点助手严格遵循 ADR 0021：应用前仅用只读 inspect 复核，点击「应用」写入草稿后才发送 applied_local 回执；取消时回传 cancel。
          const pendingProposal: PendingNodeProposal = {
            proposalId: id,
            verify: async (verifySignal?: AbortSignal) => {
              const isEditorBlocked = () => editorRef.current.blocked
              const latestBefore = analysisBinding.getState().editor
              if (!latestBefore || latestBefore.store !== editor.store || isEditorBlocked()) {
                return { valid: false, reason: '当前画布已切换或处于不可编辑状态，已阻止旧提案写入。' }
              }
              const localReasonBefore = getProposalStaleReason(latestBefore, base, effectiveSourceVersions)
              if (localReasonBefore) {
                return { valid: false, reason: localReasonBefore }
              }
              const inspected = await decide(ticket, 'inspect', id, verifySignal)
              if (controller.current.signal.aborted || verifySignal?.aborted) {
                return { valid: false, reason: '提案核验已取消，请重新确认后再应用。' }
              }
              const latestAfter = analysisBinding.getState().editor
              if (!latestAfter || latestAfter.store !== editor.store || isEditorBlocked()) {
                setStaged(false)
                return { valid: false, reason: '当前画布已切换或处于不可编辑状态，已阻止迟到的旧提案写入。' }
              }
              const localReasonAfter = getProposalStaleReason(latestAfter, base, effectiveSourceVersions)
              if (localReasonAfter) {
                setStaged(false)
                return { valid: false, reason: localReasonAfter }
              }
              if (inspected.state !== 'accepted' || inspected.stale || !inspected.candidate) {
                setStaged(false)
                setReview(inspected)
                const reason =
                  inspected.stale_reason ??
                  (inspected.state === 'expired'
                    ? '提案已超过有效期，未应用为有效确认，请重新生成。'
                    : '上游授权、字段或模型访问策略已变更，旧提案已失效，请重新生成。')
                return { valid: false, reason }
              }
              return { valid: true }
            },
            confirm: async () => {
              const confirmed = await decide(ticket, 'applied_local', id)
              if (!controller.current.signal.aborted) {
                setStaged(false)
                setReview(confirmed)
              }
              if (confirmed.state !== 'applied_local') {
                throw new ProposalReceiptRejectedError(confirmed)
              }
              nodeTarget.acknowledged()
            },
            cancel: async () => {
              const cancelled = await decide(ticket, 'cancel', id)
              if (!controller.current.signal.aborted) {
                setStaged(false)
                setReview(cancelled)
              }
            },
          }
          nodeTarget.apply(node, id, pendingProposal)
          setStaged(true)
          setReview(result)
          return
        }
        if (!latest || latest.store !== editor.store || !applyReviewed(latest, base, result, effectiveSourceVersions)) {
          setReview(await decide(ticket, 'cancel', id, signal))
          return
        }
        appliedRevisionRef.current = latest.store.getState().revision
        setApplied(true)
        result = await decide(ticket, 'applied_local', id)
        signal.throwIfAborted()
      } else if (editor.store.getState().comparison?.proposalId === id) {
        editor.store.setState({ comparison: undefined })
      }
      if (
        result.state !== 'applied_local' &&
        (action === 'applied_local' || result.state === 'conflict' || result.state === 'expired' || result.stale)
      ) {
        const latestEditor = analysisBinding.getState().editor ?? editor
        const latestState = latestEditor.store.getState()
        if (
          appliedRevisionRef.current &&
          latestState.proposalId === id &&
          latestState.revision === appliedRevisionRef.current &&
          !latestState.comparison
        ) {
          latestState.undo()
          latestEditor.store.setState({ future: [] })
        } else if (latestState.proposalId === id) {
          latestEditor.store.setState({ proposalId: undefined })
        }
        appliedRevisionRef.current = undefined
        setApplied(false)
        setFailed(false)
      } else if (result.state === 'applied_local') {
        appliedRevisionRef.current = undefined
      }
      setReview(result)
      if (result.state === 'applied_local') nodeTarget?.acknowledged()
    } catch {
      if (!signal.aborted) setFailed(true)
    } finally {
      setBusy(false)
    }
  }

  if (staged && nodeTarget) return <p role="status">已填入编辑器，核对后点击下方「应用」写入草稿并提交回执。</p>
  if (applied)
    return (
      <div role="status">
        已应用到本地草稿。
        {failed && (
          <Button size="sm" onPress={() => void act('applied_local')}>
            补交回执
          </Button>
        )}
      </div>
    )

  const staleNotice = review.stale_reason ?? localStaleReason
  if (!candidate || !hasValidSource || !current || state === 'conflict' || review.stale)
    return (
      <section
        aria-label="已过期提案"
        role="alert"
        className="flex flex-col gap-1.5 rounded-lg border border-separator bg-warning-soft p-3 text-xs leading-relaxed text-warning-soft-foreground"
      >
        <p className="font-semibold">上游已变更，提案已过期，请重新生成</p>
        {staleNotice && <p>{staleNotice}</p>}
        <div className="flex flex-wrap gap-1 pt-0.5">
          <Button size="sm" isDisabled>
            {nodeTarget ? '填入编辑器' : '应用到草稿'}
          </Button>
        </div>
      </section>
    )

  const diff = difference(base.draft.definition as Plan, candidate)
  if (!diff.nodes.size && !diff.edges.size) return <p role="status">提案与草稿一致，无需应用。</p>
  const copy = {
    draft: { plan: candidate, parameters: base.draft.parameters ?? [], selected: candidate.nodes.at(-1)?.id ?? '' },
    dataset,
    proposalId: id,
  }
  const comparing = comparison?.proposalId === id
  return (
    <section
      aria-label="画布改动提案"
      className="flex flex-col gap-2 rounded-lg border border-separator bg-surface p-3 text-xs leading-relaxed"
    >
      <div className="flex flex-wrap items-center justify-between gap-1.5">
        <h3 className="font-semibold">画布改动提案 · {formatNumber(review.operation_count)} 项</h3>
        {accessLevel && (
          <span className="rounded-sm bg-surface-secondary px-1.5 py-0.5 text-[11px] text-muted">
            模型访问档位：{modelAccessLevelLabel(accessLevel)}
          </span>
        )}
      </div>
      <p className="rounded-md bg-surface-secondary p-2 tabular-nums">
        候选结构 · {formatNumber(candidate.nodes.length)} 个节点 · {formatNumber(candidate.edges.length)} 条连线
        {review.column_count != null && ` · ${formatNumber(review.column_count)} 个输出列`}
      </p>
      {fieldBindings.length > 0 && (
        <div className="grid gap-1 rounded-md border border-separator bg-surface-secondary/60 p-2">
          <p className="font-medium text-foreground">字段绑定明细</p>
          <ul className="grid gap-0.5 text-muted">
            {fieldBindings.map((item) => (
              <li key={`${item.source_node_id ?? item.dataset_id ?? ''}-${item.field_id}-${item.usage ?? ''}`}>
                {item.usage ? (USAGE_LABELS[item.usage] ?? item.usage) : '绑定字段'}：{item.label}
                {item.field_id !== item.label ? `（${item.field_id}）` : ''} · {SOURCE_KIND_LABELS[item.source_kind]}
                {item.port ? ` / ${display(item.port)}` : ''}
              </li>
            ))}
          </ul>
        </div>
      )}
      <Changes editor={editor} base={base} plan={candidate} />
      <div className="flex flex-wrap gap-1">
        {!nodeTarget && (
          <>
            <Button
              size="sm"
              variant="outline"
              onPress={() => {
                editor.store.setState({ comparison: comparing ? undefined : copy })
              }}
            >
              {comparing ? '返回草稿' : '查看差异'}
            </Button>
            <Button
              size="sm"
              variant="outline"
              isDisabled={branch?.proposalId === id}
              onPress={() => {
                editor.store.setState({ branch: copy, comparison: copy })
              }}
            >
              {branch?.proposalId === id ? '已暂存此方案' : '暂存此方案'}
            </Button>
          </>
        )}
        <Button size="sm" isDisabled={busy || editor.blocked} onPress={() => void act('accept')}>
          {nodeTarget ? '填入编辑器' : '应用到草稿'}
        </Button>
        <Button size="sm" variant="ghost" isDisabled={busy} onPress={() => void act('reject')}>
          放弃
        </Button>
      </div>
      {failed && <p role="alert">未能确认决定，请重试。</p>}
    </section>
  )
}
