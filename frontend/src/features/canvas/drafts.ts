import { useEffect, useState } from 'react'
import { useStore } from 'zustand'
import type { AnalysisResult, CanvasItem, DraftContent, Plan } from '@/api/generated/model'
import {
  deriveAnalysisSchema,
  discardAnalysisDraft,
  getAnalysisDraft,
  saveAnalysisDraft,
  validateAnalysisDraft,
} from '@/api/generated/react-query/analysis/analysis'
import { ApiError } from '@/lib/api-client'
import { address, ancestors, issueList, type createWorkspace, type Draft, type Results } from './model'

type Store = ReturnType<typeof createWorkspace>

export function indexResults(result: AnalysisResult): Results {
  return Object.fromEntries(result.nodes.map((n) => [address(n.node_id, n.port), n]))
}

export function contentOf(current: Draft, datasetVersion: number, saved?: CanvasItem): DraftContent {
  const { plan, parameters } = current
  return {
    canvas_id: saved?.id,
    version: saved?.version,
    definition: { ...plan, nodes: plan.nodes.map((n) => ({ ...n, config: { ...n.config } })) },
    parameters,
    dataset_version: datasetVersion,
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
  let revision: string | null = null
  let queue = Promise.resolve()
  let lastPlan: Plan | undefined
  let generation = 0
  function enqueue(content: DraftContent | null, plan: Plan) {
    const token = generation
    queue = queue
      .then(async () => {
        if (token !== generation || lastPlan === plan) return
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
    const token = ++generation
    let content: DraftContent | null = null
    let conflict = false
    let nextRevision: string | null = null
    if (readDraft) {
      const response = await getAnalysisDraft({ canvas_id: item?.id })
      if (response.status !== 200) throw new Error('无法读取个人草稿')
      content = response.data.draft
      nextRevision = response.data.revision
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
    })
  }
  return {
    open,
    enqueue,
    async flush() {
      await queue
      if (store.getState().draftError) throw new Error('请先解决个人草稿同步问题')
      return revision
    },
    async discard() {
      await queue
      const { saved } = store.getState()
      if (revision) await discardAnalysisDraft({ revision, canvas_id: saved?.id })
      await open(saved, false, false)
    },
  }
}

export function useDraftSession(
  store: Store,
  manage: boolean,
  editable: boolean,
  version: number | undefined,
  dirty: boolean,
  execute: boolean,
) {
  const [session] = useState(() => createDraftSession(store))
  const {
    current: { plan, parameters },
    saved,
    conflict,
    draftReady,
    draftError,
  } = useStore(store)
  useEffect(() => {
    if (manage && !draftReady && !draftError) {
      void session.open().catch((error: unknown) => {
        store.setState({ draftError: message(error) })
      })
    }
  }, [manage, draftReady, draftError, session, store])
  useEffect(() => {
    if (!draftReady || !editable || conflict || draftError || (dirty && !version)) return
    const content = dirty && version ? contentOf(store.getState().current, version, saved) : null
    if (dirty) store.setState({ draftStatus: '正在保存个人草稿…' })
    void session.enqueue(content, plan).then(() => {
      if (store.getState().current.plan === plan && !store.getState().draftError)
        store.setState({ draftStatus: dirty ? '个人草稿已保存' : '' })
    })
  }, [draftReady, editable, conflict, draftError, dirty, plan, parameters, version, saved, session, store])
  useEffect(() => {
    store.setState({ results: {}, schema: {} })
  }, [store, version, execute])
  useEffect(() => {
    if (conflict || !version || !plan.nodes.length) return
    const controller = new AbortController()
    const { signal } = controller
    const validate = async () => {
      const response =
        saved && !dirty
          ? await deriveAnalysisSchema(saved.id, { version: saved.version }, { signal })
          : await validateAnalysisDraft(contentOf({ plan, parameters, selected: '' }, version, saved), { signal })
      if (signal.aborted || plan !== store.getState().current.plan) return
      if (response.status !== 200) throw new Error('无法推导列结构')
      const result = response.data
      store.setState({
        schema: indexResults(result),
        issues: 'issues' in result ? issueList.parse(result.issues) : [],
        validationError: '',
      })
    }
    const timer = window.setTimeout(() => {
      void validate().catch((error: unknown) => {
        if (!signal.aborted && store.getState().current.plan === plan)
          store.setState({ validationError: message(error), schema: {}, results: {} })
      })
    }, 250)
    return () => {
      window.clearTimeout(timer)
      controller.abort()
    }
  }, [conflict, dirty, plan, parameters, saved, store, version, execute])
  return session
}
