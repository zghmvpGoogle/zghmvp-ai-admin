import { useEffect, useEffectEvent, useLayoutEffect, useRef, useState } from 'react'
import { useStore } from 'zustand'
import type { AnalysisResult, CanvasItem, DraftContent, DraftValidation, Parameter, Plan } from '@/api/generated/model'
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
import {
  address,
  canonical,
  inspectPlanIntegrity,
  isDatabaseInput,
  isDraftDirty,
  issueList,
  type createWorkspace,
  type Draft,
  type Results,
} from './model'
import type { Catalogue } from './schema'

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

function didDatasetVersionsChange(prev: Versions | undefined, next: Versions | undefined): boolean {
  if (!prev) return false
  const prevEntries = Object.entries(prev)
  if (prevEntries.length === 0) return false
  // 此前存在数据库依赖，但当前被撤权或目录不可用，必须中止在途运行并清理旧结果。
  if (!next) return true
  const nextKeys = Object.keys(next)
  // 当前画布已无数据库依赖（如切到纯文件或空白画布），不算服务端版本更新。
  if (nextKeys.length === 0) return false
  return prevEntries.length !== nextKeys.length || prevEntries.some(([id, version]) => next[id] !== version)
}

export function contentOf(
  current: Draft,
  versions: Versions,
  saved?: CanvasItem,
  projectId?: string | null,
): DraftContent {
  const { plan, parameters } = current
  const selected: Versions = {}
  for (const node of plan.nodes) {
    if (node.type !== 'dataset' || !node.config.dataset_id) continue
    const id = node.config.dataset_id
    const version = versions[id]
    if (version === undefined) throw new Error('草稿依赖的数据集不可用，请重新打开')
    selected[id] = version
  }
  const effectiveProjectId = saved ? (saved.project_id ?? undefined) : (projectId ?? undefined)
  return {
    canvas_id: saved?.id,
    version: saved?.version,
    ...(effectiveProjectId ? { project_id: effectiveProjectId } : {}),
    definition: { ...plan, nodes: plan.nodes.map((n) => ({ ...n, config: { ...n.config } })) },
    parameters,
    dataset_versions: selected,
  }
}

export function draftContentKey(content: DraftContent | null, canvasId?: string, projectId?: string): string {
  if (!content) {
    return JSON.stringify({
      deleted: true,
      canvas_id: canvasId ?? null,
      project_id: canvasId ? null : (projectId ?? null),
    })
  }
  return JSON.stringify(
    {
      deleted: false,
      canvas_id: content.canvas_id ?? null,
      version: content.version ?? null,
      project_id: content.project_id ?? null,
      definition: content.definition,
      parameters: content.parameters ?? [],
      dataset_versions: content.dataset_versions,
    },
    canonical,
  )
}

function restore(content: DraftContent, specs?: Catalogue): { draft?: Draft; corrupted?: string } {
  const plan = content.definition as Plan
  const integrity = inspectPlanIntegrity(plan, specs)[0]
  if (integrity) return { corrupted: integrity.message }
  return {
    draft: { plan, parameters: content.parameters ?? [], selected: plan.nodes.at(-1)?.id ?? '' },
  }
}

function isConflictError(error: unknown): boolean {
  return error instanceof ApiError && (error.code === 'OBJECT_VERSION_CONFLICT' || error.status === 409)
}

function message(error: unknown) {
  if (isConflictError(error)) return '画布、数据集或个人草稿已有更新，请重新打开或丢弃当前草稿。未覆盖新版本。'
  return error instanceof Error ? error.message : '无法同步个人草稿，请重试。'
}

function createLinkedController(external?: AbortSignal) {
  const controller = new AbortController()
  if (external) {
    if (external.aborted) {
      controller.abort(external.reason)
    } else {
      const forward = () => {
        controller.abort(external.reason)
      }
      external.addEventListener('abort', forward, { once: true })
      controller.signal.addEventListener(
        'abort',
        () => {
          external.removeEventListener('abort', forward)
        },
        { once: true },
      )
    }
  }
  return controller
}

export interface OpenOptions {
  preserveOfficial?: boolean
  specs?: Catalogue
  projectId?: string
  onApplied?: () => void
}

const UNLOADED = Symbol('unloaded')

// 串行写入并在发送时读取上一份修订号。正式保存或切换画布前等待最后一次写入。
export function createDraftSession(store: Store) {
  const sessionVersion = sessionStore.getState().sessionVersion
  let revision: string | null = null
  let activeProjectId: string | undefined
  let queue: Promise<void> = Promise.resolve()
  let lastSavedKey: string | null = null
  let generation = 0
  let timer: number | undefined
  let pending: (() => void) | undefined
  let writing = 0
  let activeLoad: AbortController | null = null

  function cancelPending() {
    window.clearTimeout(timer)
    timer = undefined
    pending = undefined
  }
  function sendPending() {
    const send = pending
    cancelPending()
    send?.()
  }
  function abortActiveLoad() {
    activeLoad?.abort()
    activeLoad = null
  }
  function schedule(content: DraftContent | null, plan: Plan, parameters?: Parameter[]) {
    cancelPending()
    const token = generation
    const key = draftContentKey(content, content?.canvas_id ?? store.getState().saved?.id, activeProjectId)
    pending = () => {
      void enqueue(content).then((outcome) => {
        if (token !== generation) return
        const latest = store.getState()
        if (
          latest.current.plan !== plan ||
          (parameters !== undefined && latest.current.parameters !== parameters) ||
          latest.draftError
        )
          return
        if (outcome.written) {
          store.setState({ draftStatus: outcome.saved ? '个人草稿已保存' : '' })
        } else if (lastSavedKey === key) {
          store.setState({ draftStatus: content ? '个人草稿已保存' : '' })
        }
      })
    }
    timer = window.setTimeout(sendPending, 600)
  }
  function enqueue(content: DraftContent | null): Promise<{ written: boolean; saved: boolean }> {
    const token = generation
    const savedId = store.getState().saved?.id
    const slotProjectId = savedId ? undefined : (content?.project_id ?? activeProjectId)
    const key = draftContentKey(content, content?.canvas_id ?? savedId, slotProjectId ?? undefined)
    let outcome = { written: false, saved: false }
    writing += 1
    queue = queue
      .then(async () => {
        if (token !== generation || key === lastSavedKey) return
        if (sessionVersion !== sessionStore.getState().sessionVersion) throw new Error('会话已切换，个人草稿未同步')
        if (content) {
          const response = await saveAnalysisDraft({ ...content, revision })
          if (response.status !== 200 || !response.data.revision) throw new Error('个人草稿保存失败')
          revision = response.data.revision
          lastSavedKey = key
          outcome = { written: true, saved: true }
        } else if (revision) {
          await discardAnalysisDraft({
            revision,
            canvas_id: savedId,
            ...(!savedId && slotProjectId ? { project_id: slotProjectId } : {}),
          })
          revision = null
          lastSavedKey = key
          outcome = { written: true, saved: false }
        } else {
          lastSavedKey = key
        }
      })
      .catch((error: unknown) => {
        if (token === generation) {
          store.setState({
            draftError: message(error),
            draftConflictError: isConflictError(error),
            draftStatus: '',
          })
        }
      })
      .finally(() => {
        writing = Math.max(0, writing - 1)
      })
    return queue.then(() => outcome)
  }

  async function applyOpened(
    item: CanvasItem | undefined,
    keep: boolean,
    readDraft: boolean,
    token: number,
    signal: AbortSignal,
    options?: OpenOptions,
  ) {
    let content: DraftContent | null = null
    let draftUnavailable = false
    let conflict = false
    let nextRevision: string | null = null
    const slotProjectId = item ? undefined : options?.projectId
    if (readDraft) {
      const response = await getAnalysisDraft(
        {
          canvas_id: item?.id,
          ...(!item?.id && slotProjectId ? { project_id: slotProjectId } : {}),
        },
        { signal },
      )
      signal.throwIfAborted()
      if (token !== generation) return
      if (response.status !== 200) throw new Error('无法读取个人草稿')
      content = response.data.draft
      nextRevision = response.data.revision
      draftUnavailable = response.data.unavailable
      if (draftUnavailable && (!nextRevision || content)) throw new Error('个人草稿状态异常，请重新打开')
      conflict = response.data.conflict || (!!item && !!content && item.version !== content.version)
    }
    if (generation !== token || signal.aborted) return

    const preserveOfficial = !!options?.preserveOfficial && (!!content || draftUnavailable)
    const officialIntegrity = item ? inspectPlanIntegrity(item.definition, options?.specs)[0] : undefined
    const restoredResult = !preserveOfficial && content ? restore(content, options?.specs) : {}

    options?.onApplied?.()
    store.getState().open(item, keep)
    activeProjectId = slotProjectId
    revision = nextRevision

    if (preserveOfficial) {
      lastSavedKey = null
      store.setState({
        draftStatus: '正在查看正式版（检测到未恢复的个人草稿）',
        draftError: '',
        draftConflictError: false,
        draftCorrupted: officialIntegrity?.message ?? '',
        pendingDraft: {
          draft: content,
          revision: nextRevision,
          conflict,
          unavailable: draftUnavailable,
        },
        conflict: false,
        draftReady: true,
        draftUnavailable: false,
      })
      return
    }

    if (restoredResult.corrupted) {
      lastSavedKey = null
      store.setState({
        draftStatus: '',
        draftError: '',
        draftConflictError: false,
        draftCorrupted: restoredResult.corrupted,
        pendingDraft: undefined,
        conflict,
        draftReady: true,
        draftUnavailable,
      })
      return
    }

    const restored = restoredResult.draft
    const shouldIsolatePrivateDraft = Boolean(restored && item && isDraftDirty(restored, item))
    lastSavedKey = restored
      ? draftContentKey(content, item?.id, slotProjectId)
      : draftContentKey(null, item?.id, slotProjectId)
    store.setState({
      ...(restored ? { current: restored } : {}),
      draftStatus: restored ? '已恢复个人草稿' : '',
      draftError: '',
      draftConflictError: false,
      draftCorrupted: restored ? '' : (officialIntegrity?.message ?? ''),
      pendingDraft: undefined,
      privateDraftIsolated: shouldIsolatePrivateDraft,
      conflict,
      draftReady: true,
      draftUnavailable,
    })
  }

  async function open(item?: CanvasItem, keep = false, readDraft = true, signal?: AbortSignal, options?: OpenOptions) {
    cancelPending()
    abortActiveLoad()
    const token = ++generation
    const controller = createLinkedController(signal)
    activeLoad = controller
    try {
      await applyOpened(item, keep, readDraft, token, controller.signal, options)
    } finally {
      if (activeLoad === controller) activeLoad = null
    }
  }

  async function load(id: string, keep = false, readDraft = true, signal?: AbortSignal, options?: OpenOptions) {
    cancelPending()
    abortActiveLoad()
    const token = ++generation
    const controller = createLinkedController(signal)
    activeLoad = controller
    try {
      const response = await getAnalysisCanvas(id, { signal: controller.signal })
      controller.signal.throwIfAborted()
      if (generation !== token) return undefined
      if (response.status !== 200) throw new Error('画布不可用')
      await applyOpened(response.data, keep, readDraft, token, controller.signal, options)
      if (generation !== token || controller.signal.aborted) return undefined
      return response.data
    } finally {
      if (activeLoad === controller) activeLoad = null
    }
  }

  async function abandonAndOpen(
    item?: CanvasItem,
    keep = false,
    readDraft = true,
    signal?: AbortSignal,
    options?: OpenOptions,
  ) {
    cancelPending()
    store.setState({ draftError: '', draftConflictError: false, draftCorrupted: '' })
    await open(item, keep, readDraft, signal, options)
  }

  async function abandonAndLoad(
    id: string,
    keep = false,
    readDraft = true,
    signal?: AbortSignal,
    options?: OpenOptions,
  ) {
    cancelPending()
    store.setState({ draftError: '', draftConflictError: false, draftCorrupted: '' })
    return load(id, keep, readDraft, signal, options)
  }

  function restorePendingDraft(specs?: Catalogue) {
    const state = store.getState()
    const pendingInfo = state.pendingDraft
    if (!pendingInfo) return
    if (pendingInfo.unavailable) {
      store.setState({
        pendingDraft: undefined,
        draftUnavailable: true,
        conflict: pendingInfo.conflict,
        draftStatus: '',
      })
      return
    }
    if (!pendingInfo.draft) {
      store.setState({ pendingDraft: undefined, draftStatus: '' })
      return
    }
    const restored = restore(pendingInfo.draft, specs)
    if (restored.corrupted) {
      store.setState({
        pendingDraft: undefined,
        draftCorrupted: restored.corrupted,
        conflict: pendingInfo.conflict,
        draftStatus: '',
      })
      return
    }
    const shouldIsolatePrivateDraft = Boolean(
      restored.draft && state.saved && isDraftDirty(restored.draft, state.saved),
    )
    lastSavedKey = draftContentKey(pendingInfo.draft, state.saved?.id)
    store.setState({
      ...(restored.draft ? { current: restored.draft } : {}),
      pendingDraft: undefined,
      privateDraftIsolated: shouldIsolatePrivateDraft,
      conflict: pendingInfo.conflict,
      draftCorrupted: '',
      draftStatus: '已恢复个人草稿',
      results: {},
      schema: {},
      run: undefined,
      stale: new Set(),
      issues: [],
      validationError: '',
      revision: crypto.randomUUID(),
    })
  }

  return {
    open,
    load,
    abandonAndOpen,
    abandonAndLoad,
    restorePendingDraft,
    schedule,
    cancelPending,
    sendPending,
    hasPendingWork: () => pending !== undefined || writing > 0 || Boolean(store.getState().draftError),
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
      const slotProjectId = saved?.id ? undefined : activeProjectId
      if (revision) {
        try {
          await discardAnalysisDraft({
            revision,
            canvas_id: saved?.id,
            ...(!saved?.id && slotProjectId ? { project_id: slotProjectId } : {}),
          })
        } catch (error: unknown) {
          if (isConflictError(error)) {
            throw new Error('个人草稿已在其他位置更新，请先重新打开画布后再确认是否丢弃。', { cause: error })
          }
          throw error
        }
      }
      revision = null
      await open(saved, false, false, undefined, { projectId: slotProjectId })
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
  options?: {
    specs?: Catalogue
    onVersionsChanged?: () => void
    onStaleCanvasRejected?: (canvasId: string) => void
    projectId?: string
  },
) {
  const [session] = useState(() => createDraftSession(store))
  const projectId = options?.projectId
  const slotProjectId = initialCanvasId ? undefined : projectId
  const specsRef = useRef(options?.specs)
  const versionsRef = useRef(versions)
  useLayoutEffect(() => {
    specsRef.current = options?.specs
    versionsRef.current = versions
  })
  const versionsKey = versions ? JSON.stringify(Object.entries(versions).sort(([a], [b]) => a.localeCompare(b))) : ''
  const onVersionsChanged = useEffectEvent(() => {
    options?.onVersionsChanged?.()
  })
  // 403 会触发权限校准和路由刷新，回调引用变化不应重启恢复请求。
  const clearCanvasId = useEffectEvent((rejectedId?: string) => {
    if (rejectedId) options?.onStaleCanvasRejected?.(rejectedId)
    onCanvasChange()
  })
  const slotKey = initialCanvasId ? `canvas:${initialCanvasId}` : `new:${slotProjectId ?? ''}`
  const prevInitialRef = useRef<string | typeof UNLOADED>(UNLOADED)
  const {
    current: { plan, parameters },
    saved,
    conflict,
    draftReady,
    draftError,
    draftCorrupted,
    pendingDraft,
  } = useStore(store)

  useEffect(() => {
    if (!canRead) return
    const previous = prevInitialRef.current
    const propChanged = previous !== UNLOADED && previous !== slotKey
    const storeMatches =
      draftReady && store.getState().saved?.id === initialCanvasId && (!propChanged || Boolean(initialCanvasId))
    if (propChanged) {
      prevInitialRef.current = slotKey
      if (storeMatches) return
    } else if (draftReady || draftError) {
      return
    } else {
      prevInitialRef.current = slotKey
    }
    const controller = new AbortController()
    let settled = false
    const targetId = initialCanvasId
    const loadOptions: OpenOptions = {
      specs: specsRef.current,
      projectId: slotProjectId,
      onApplied: () => {
        settled = true
      },
    }
    const restoreTask = propChanged
      ? targetId
        ? session.abandonAndLoad(targetId, false, true, controller.signal, loadOptions)
        : session.abandonAndOpen(undefined, false, true, controller.signal, loadOptions)
      : targetId
        ? session.load(targetId, false, true, controller.signal, loadOptions)
        : session.open(undefined, false, true, controller.signal, loadOptions)
    void restoreTask
      .then(() => {
        settled = true
      })
      .catch((error: unknown) => {
        settled = true
        if (controller.signal.aborted) return
        if (targetId && error instanceof ApiError && (error.status === 403 || error.status === 404)) {
          // 路由清除失效编号后，由同一恢复流程读取新画布的个人草稿。
          clearCanvasId(targetId)
          return
        }
        store.setState({
          draftError: message(error),
          draftConflictError: isConflictError(error),
          draftStatus: '',
        })
      })
    return () => {
      if (!settled) {
        controller.abort()
        // React StrictMode 双重挂载或请求未完成即卸载时回滚追踪值，保证下次挂载重新发起。
        prevInitialRef.current = previous
      }
    }
  }, [canRead, draftReady, draftError, initialCanvasId, slotKey, slotProjectId, session, store])

  // 离开画布页时立即处理最后一次编辑。切换租户或退出时，队列会在发送前检查会话代次。
  useEffect(() => session.sendPending, [session])

  useEffect(() => {
    const currentVersions = versionsRef.current
    if (!draftReady || !editable || conflict || draftError || draftCorrupted || (dirty && !currentVersions)) {
      session.cancelPending()
      return
    }
    if (!dirty && pendingDraft) {
      session.cancelPending()
      return
    }
    let content: DraftContent | null = null
    if (dirty && currentVersions) {
      try {
        content = contentOf(store.getState().current, currentVersions, saved, projectId)
      } catch (error: unknown) {
        session.cancelPending()
        store.setState({ draftError: message(error), draftConflictError: false, draftStatus: '' })
        return
      }
    }
    if (dirty) store.setState({ draftStatus: '正在保存个人草稿…' })
    session.schedule(content, plan, parameters)
  }, [
    draftReady,
    editable,
    conflict,
    draftError,
    draftCorrupted,
    pendingDraft,
    dirty,
    plan,
    parameters,
    versionsKey,
    saved,
    projectId,
    session,
    store,
  ])

  const prevVersionsRef = useRef<Versions | undefined>(versions)
  const prevExecuteRef = useRef(execute)
  useLayoutEffect(() => {
    const prevVersions = prevVersionsRef.current
    const prevExecute = prevExecuteRef.current
    prevVersionsRef.current = versionsRef.current
    prevExecuteRef.current = execute
    const versionsChanged = didDatasetVersionsChange(prevVersions, versionsRef.current)
    const executeChanged = prevExecute !== execute
    if (!versionsChanged && !executeChanged) return
    if (versionsChanged) onVersionsChanged()
    store.getState().clearRun()
    store.setState({ schema: {}, sqlPending: undefined })
  }, [store, versionsKey, execute])

  useEffect(() => {
    const currentVersions = versionsRef.current
    if (
      conflict ||
      draftCorrupted ||
      !currentVersions ||
      !plan.nodes.length ||
      plan.nodes.some(isDatabaseInput) ||
      inspectPlanIntegrity(plan, specsRef.current).length > 0 ||
      // 只读协同实时视图收到他人未发布草稿更新时，不得调用仅限可写用户的 /draft/validate 接口
      (dirty && !editable)
    )
      return
    const controller = new AbortController()
    const { signal } = controller
    const validate = async () => {
      const response =
        saved && !dirty
          ? await deriveAnalysisSchema(saved.id, { version: saved.version }, { signal })
          : await validateAnalysisDraft(
              contentOf({ plan, parameters, selected: '' }, currentVersions, saved, projectId),
              {
                signal,
              },
            )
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
  }, [conflict, draftCorrupted, dirty, editable, plan, parameters, saved, projectId, store, versionsKey, execute])

  return session
}
