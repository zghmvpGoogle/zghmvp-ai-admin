import { useEffect, useEffectEvent, useLayoutEffect, useState } from 'react'
import { useStore } from 'zustand'
import type { AnalysisResult, CanvasItem, DraftContent, DraftValidation, Plan } from '@/api/generated/model'
import {
  deriveAnalysisSchema,
  discardAnalysisDraft,
  getAnalysisCanvas,
  getAnalysisDraft,
  saveAnalysisDraft,
  validateAnalysisDraft,
} from '@/api/generated/react-query/analysis/analysis'
import { ApiError } from '@/lib/api-client'
import { sessionStore } from '@/stores/session-store'
import { address, ancestors, isSource, issueList, type createWorkspace, type Draft, type Results } from './model'

type Store = ReturnType<typeof createWorkspace>

function validationState(result: AnalysisResult | DraftValidation) {
  return 'issues' in result
    ? { issues: issueList.parse(result.issues), sqlPending: result.sql_pending }
    : { issues: [], sqlPending: [] }
}

export function indexResults(result: AnalysisResult): Results {
  return Object.fromEntries(result.nodes.map((n) => [address(n.node_id, n.port), n]))
}

type Versions = DraftContent['dataset_versions']

export function contentOf(current: Draft, versions: Versions, saved?: CanvasItem): DraftContent {
  const { plan, parameters } = current
  const selected: Versions = {}
  for (const node of plan.nodes) {
    if (!isSource(node) || !node.config.dataset_id) continue
    const id = node.config.dataset_id
    const version = versions[id]
    if (version === undefined) throw new Error('草稿依赖的数据集不可用，请重新打开')
    selected[id] = version
  }
  return {
    canvas_id: saved?.id,
    version: saved?.version,
    definition: { ...plan, nodes: plan.nodes.map((n) => ({ ...n, config: { ...n.config } })) },
    parameters,
    dataset_versions: selected,
  }
}

function restore(content: DraftContent): Draft {
  // 编辑器允许必填值留空。完整的节点契约在正式保存和每次受保护预览前另行校验。
  const plan = content.definition as Plan
  for (const node of plan.nodes) ancestors(plan, node.id)
  return { plan, parameters: content.parameters ?? [], selected: plan.nodes.at(-1)?.id ?? '' }
}

function message(error: unknown) {
  if (error instanceof ApiError && error.code === 'OBJECT_VERSION_CONFLICT')
    return '画布、数据集或个人草稿已有更新，请重新打开。当前修改未覆盖新版本。'
  return error instanceof Error ? error.message : '无法同步个人草稿，请重试。'
}

// 串行写入并在发送时读取上一份修订号。正式保存或切换画布前等待最后一次写入。
export function createDraftSession(store: Store) {
  const sessionVersion = sessionStore.getState().sessionVersion
  let revision: string | null = null
  let queue = Promise.resolve()
  let lastPlan: Plan | undefined
  let generation = 0
  let timer: number | undefined
  let pending: (() => void) | undefined
  function cancelPending() {
    window.clearTimeout(timer)
    pending = undefined
  }
  function sendPending() {
    const send = pending
    cancelPending()
    send?.()
  }
  function schedule(content: DraftContent | null, plan: Plan) {
    cancelPending()
    pending = () => {
      void enqueue(content, plan).then(() => {
        if (store.getState().current.plan === plan && !store.getState().draftError)
          store.setState({ draftStatus: content ? '个人草稿已保存' : '' })
      })
    }
    timer = window.setTimeout(sendPending, 600)
  }
  function enqueue(content: DraftContent | null, plan: Plan) {
    const token = generation
    queue = queue
      .then(async () => {
        if (token !== generation || lastPlan === plan) return
        if (sessionVersion !== sessionStore.getState().sessionVersion) throw new Error('会话已切换，个人草稿未同步')
        if (content) {
          const response = await saveAnalysisDraft({ ...content, revision })
          if (response.status !== 200 || !response.data.revision) throw new Error('个人草稿保存失败')
          revision = response.data.revision
        } else if (revision) {
          await discardAnalysisDraft({ revision, canvas_id: store.getState().saved?.id })
          revision = null
        }
        lastPlan = plan
      })
      .catch((error: unknown) => {
        if (token === generation) store.setState({ draftError: message(error) })
      })
    return queue
  }
  async function open(item?: CanvasItem, keep = false, readDraft = true) {
    cancelPending()
    const token = ++generation
    let content: DraftContent | null = null
    let draftUnavailable = false
    let conflict = false
    let nextRevision: string | null = null
    if (readDraft) {
      const response = await getAnalysisDraft({ canvas_id: item?.id })
      if (response.status !== 200) throw new Error('无法读取个人草稿')
      content = response.data.draft
      nextRevision = response.data.revision
      draftUnavailable = response.data.unavailable
      if (draftUnavailable && (!nextRevision || content)) throw new Error('个人草稿状态异常，请重新打开')
      conflict = response.data.conflict || (!!item && !!content && item.version !== content.version)
    }
    if (generation !== token) return
    const restored = content && restore(content)
    store.getState().open(item, keep)
    revision = nextRevision
    lastPlan = restored?.plan ?? store.getState().current.plan
    store.setState({
      ...(restored ? { current: restored } : {}),
      draftStatus: restored ? '已恢复个人草稿' : '',
      draftError: '',
      conflict,
      draftReady: true,
      draftUnavailable,
    })
  }
  async function load(id: string, keep = false, readDraft = true, signal?: AbortSignal) {
    const response = await getAnalysisCanvas(id, { signal })
    signal?.throwIfAborted()
    if (response.status !== 200) throw new Error('画布不可用')
    await open(response.data, keep, readDraft)
    return response.data
  }
  return {
    open,
    load,
    schedule,
    cancelPending,
    sendPending,
    async flush() {
      sendPending()
      await queue
      if (store.getState().draftError) throw new Error('请先解决个人草稿同步问题')
      return revision
    },
    async discard() {
      cancelPending()
      await queue
      const { saved } = store.getState()
      if (revision) await discardAnalysisDraft({ revision, canvas_id: saved?.id })
      await open(saved, false, false)
    },
  }
}

export function useDraftSession(
  store: Store,
  canRead: boolean,
  editable: boolean,
  versions: Versions | undefined,
  dirty: boolean,
  execute: boolean,
  onCanvasChange: (id?: string) => void,
  initialCanvasId?: string,
) {
  const [session] = useState(() => createDraftSession(store))
  // 403 会触发权限校准和路由刷新，回调引用变化不应重启恢复请求。
  const clearCanvasId = useEffectEvent(() => {
    onCanvasChange()
  })
  const {
    current: { plan, parameters },
    saved,
    conflict,
    draftReady,
    draftError,
  } = useStore(store)
  useEffect(() => {
    if (canRead && !draftReady && !draftError) {
      const controller = new AbortController()
      const restore = initialCanvasId ? session.load(initialCanvasId, false, true, controller.signal) : session.open()
      void restore.catch((error: unknown) => {
        if (controller.signal.aborted) return
        if (initialCanvasId && error instanceof ApiError && (error.status === 403 || error.status === 404)) {
          // 路由清除失效编号后，由同一恢复流程读取新画布的个人草稿。
          clearCanvasId()
          return
        }
        store.setState({ draftError: message(error) })
      })
      return () => {
        controller.abort()
      }
    }
  }, [canRead, draftReady, draftError, initialCanvasId, session, store])
  // 离开画布页时立即处理最后一次编辑。切换租户或退出时，队列会在发送前检查会话代次。
  useEffect(() => session.sendPending, [session])
  useEffect(() => {
    if (!draftReady || !editable || conflict || draftError || (dirty && !versions)) {
      session.cancelPending()
      return
    }
    const content = dirty && versions ? contentOf(store.getState().current, versions, saved) : null
    if (dirty) store.setState({ draftStatus: '正在保存个人草稿…' })
    session.schedule(content, plan)
  }, [draftReady, editable, conflict, draftError, dirty, plan, parameters, versions, saved, session, store])
  useLayoutEffect(() => {
    store.getState().clearRun()
    store.setState({ schema: {}, sqlPending: undefined })
  }, [store, versions, execute])
  useEffect(() => {
    if (conflict || !versions || !plan.nodes.length) return
    const controller = new AbortController()
    const { signal } = controller
    const validate = async () => {
      const response =
        saved && !dirty
          ? await deriveAnalysisSchema(saved.id, { version: saved.version }, { signal })
          : await validateAnalysisDraft(contentOf({ plan, parameters, selected: '' }, versions, saved), { signal })
      if (signal.aborted || plan !== store.getState().current.plan) return
      if (response.status !== 200) throw new Error('无法推导列结构')
      const result = response.data
      store.setState({
        schema: indexResults(result),
        ...validationState(result),
        validationError: '',
      })
    }
    const timer = window.setTimeout(() => {
      void validate().catch((error: unknown) => {
        if (!signal.aborted && store.getState().current.plan === plan) {
          store.getState().clearRun()
          store.setState({ validationError: message(error), schema: {}, sqlPending: undefined })
        }
      })
    }, 250)
    return () => {
      window.clearTimeout(timer)
      controller.abort()
    }
  }, [conflict, dirty, plan, parameters, saved, store, versions, execute])
  return session
}
