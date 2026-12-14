import { Button } from '@heroui/react'
import { useMutation } from '@tanstack/react-query'
import {
  Crosshair,
  Database,
  FileSpreadsheet,
  FolderOpen,
  GitBranch,
  LayoutDashboard,
  PanelLeftClose,
  PanelLeftOpen,
  Play,
  Plus,
  Redo2,
  RotateCcw,
  Save,
  TableProperties,
  Undo2,
} from 'lucide-react'
import { useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { useStore } from 'zustand'
import type { CanvasItem, DatasetItem, Position, RunParameters } from '@/api/generated/model'
import {
  confirmAnalysisPython,
  deleteAnalysisCanvas,
  getListAnalysisDatasetsQueryKey,
  getListAnalysisNodeTypesQueryKey,
  grantAnalysisCanvas,
  saveAnalysisCanvas,
  useListAnalysisDatasets,
  useListAnalysisNodeTypes,
} from '@/api/generated/react-query/analysis/analysis'
import { GetAnalysisRun200Response } from '@/api/generated/zod/analysis/analysis.zod'
import { hasPermission } from '@/components/common/Can'
import { ProSelect } from '@/components/common/ProSelect'
import { useAnalysisBinding } from '@/features/ai/analysis-context'
import { ApiError } from '@/lib/api-client'
import { formatNumber } from '@/lib/format'
import { withTenantQueryKey } from '@/lib/query-client'
import { sessionManager } from '@/lib/session-manager'
import {
  clearScopedCanvasOwnership,
  registerWorkspaceSwitchGuard,
  resolveScopedCanvasId,
} from '@/lib/workspace-switch-guard'
import { describeSelection } from './assistant'
import { CanvasGraph, layout } from './CanvasGraph'
import { Dialog } from './Dialogs'
import { contentOf, useDraftSession } from './drafts'
import { useExcelPreflight } from './ExcelPreflight'
import { Library, RunDialog, SaveDialog, ShareDialog } from './Library'
import {
  address,
  affectedByRemoveBranch,
  codeLineage,
  createWorkspace,
  describeIssue,
  draftIssues,
  formatAnalysisActionError,
  inspectPlanIntegrity,
  isDatabaseInput,
  isDraftDirty,
  isSource,
  issueList,
  needsConfirmation,
  nodeDisplayName,
  placeNode,
  removeBranch,
  removeNodeOnly,
  runPorts,
  safeAncestors,
  savedPythonPending,
  structure,
  unconfigured,
  validateDraft,
  type Step,
} from './model'
import { NodeEditor } from './NodeEditor'
import { NodeLibrary } from './NodeLibrary'
import { difference } from './proposal'
import { codeDigest, PythonConfirmation } from './PythonConfirmation'
import { ResultDock, Workbench } from './ResultDock'
import { useCanvasRun } from './run'
import { allowed, catalogue, type Spec } from './schema'

type ModalState =
  | { type: 'library' | 'save' | 'remove' | 'confirm' | 'discard' }
  | { type: 'edit'; node: Step }
  | { type: 'run'; target?: string; port?: string }
  | { type: 'delete' | 'share'; item: CanvasItem }
  | { type: 'replace'; item?: CanvasItem; run: boolean }

interface CanvasPageProps {
  initialCanvasId?: string
  onCanvasChange: (id?: string) => void
}

function SourceEntryIcon({ entry }: { entry: Step }) {
  if (entry.type === 'excel') return <FileSpreadsheet size={14} className="shrink-0 text-link" aria-hidden />
  if (isDatabaseInput(entry)) return <TableProperties size={14} className="shrink-0 text-link" aria-hidden />
  return <Database size={14} className="shrink-0 text-link" aria-hidden />
}

export function CanvasPage({ initialCanvasId, onCanvasChange }: CanvasPageProps) {
  const session = useStore(sessionManager.store, (s) => s.session)
  const tenant = session?.tenant?.tenant_id ?? null
  const can = (code: string) => hasPermission(session?.permissions, code)
  const canRead = can('analysis:canvas:read')
  const manage = can('analysis:canvas:manage')
  const execute = can('analysis:canvas:execute')
  const author = can('analysis:python:author')

  const { effectiveCanvasId, staleCrossTenant } = useMemo(
    () => resolveScopedCanvasId(sessionManager, tenant, initialCanvasId),
    [tenant, initialCanvasId],
  )

  const syncRouteCanvasId = useCallback(
    (id?: string) => {
      if (id && tenant) {
        resolveScopedCanvasId(sessionManager, tenant, id)
      } else {
        clearScopedCanvasOwnership(sessionManager)
      }
      onCanvasChange(id)
    },
    [onCanvasChange, tenant],
  )

  useEffect(() => {
    if (staleCrossTenant) {
      clearScopedCanvasOwnership(sessionManager)
      onCanvasChange(undefined)
    }
  }, [staleCrossTenant, onCanvasChange])

  const query = useListAnalysisDatasets({
    query: {
      queryKey: withTenantQueryKey(getListAnalysisDatasetsQueryKey(), tenant),
      enabled: !!tenant && can('analysis:dataset:read'),
    },
  })
  const datasets = useMemo(() => (query.data?.status === 200 ? query.data.data.items : []), [query.data])

  const types = useListAnalysisNodeTypes({
    query: {
      queryKey: withTenantQueryKey(getListAnalysisNodeTypesQueryKey(), tenant),
      enabled: !!tenant && canRead,
      select: (response) => catalogue(response.status === 200 ? response.data.items : []),
    },
  })
  const catalog = types.data
  const specs = useMemo(() => catalog ?? {}, [catalog])
  const source = specs.dataset

  const [store] = useState(createWorkspace)
  const [fitRequest, requestFit] = useState(0)
  const [collapsed, collapse] = useState(false)
  const [revealRequest, requestReveal] = useState<{ id: string }>()
  const [liveMessage, setLiveMessage] = useState('')
  const [addFeedback, setAddFeedback] = useState('')
  const narrow = useRef<boolean | undefined>(undefined)

  const announce = useCallback((text: string) => {
    setLiveMessage(text)
  }, [])

  const observeWidth = useCallback((container: HTMLDivElement | null) => {
    if (!container) return
    const observer = new ResizeObserver(([entry]) => {
      if (!entry?.contentRect.width) return
      const next = entry.contentRect.width < 640
      if (next !== narrow.current) {
        narrow.current = next
        requestReveal(undefined)
        collapse(next)
      }
    })
    observer.observe(container)
    return () => {
      observer.disconnect()
    }
  }, [])

  const {
    current,
    comparison,
    branch,
    proposalId,
    past,
    future,
    saved,
    schema: known,
    sqlPending,
    results,
    inputEdge,
    inspectInput,
    stale,
    run: lastRun,
    undo,
    redo,
    edit,
    select,
    issues,
    draftStatus,
    draftError,
    draftConflictError,
    draftCorrupted,
    pendingDraft,
    draftReady,
    draftUnavailable,
    conflict,
    validationError,
  } = useStore(store)

  const { plan, selected, parameters } = current
  const execution = useCanvasRun(plan, catalog)
  const excel = useExcelPreflight(store)
  const pendingRun = useRef<{ canvasId?: string; values: RunParameters } | null>(null)
  const saveReasonId = useId()
  const runReasonId = useId()

  useLayoutEffect(() => {
    // 路由可能先于工作区切换。配方从列表直接运行时，路由同步到本次画布仍然有效。
    if (pendingRun.current?.canvasId !== effectiveCanvasId) pendingRun.current = null
  }, [effectiveCanvasId])

  const progress = lastRun?.state === 'running' ? execution.nodes : (lastRun?.nodes ?? [])
  const failed = progress.find((n) => n.state === 'failed')

  // 服务端分析凭据有效期五分钟。从发起时计时，避免再次选中节点后复用过期凭据。
  useEffect(() => {
    if (!lastRun || lastRun.candidate || lastRun.state !== 'succeeded') return
    const timer = window.setTimeout(
      () => {
        store.setState((s) =>
          s.run !== lastRun
            ? s
            : {
                results: Object.fromEntries(
                  Object.entries(s.results).map(([k, r]) => [k, r && { ...r, evidence: null }]),
                ),
              },
        )
      },
      Math.max(0, lastRun.started + 300_000 - Date.now()),
    )
    return () => {
      window.clearTimeout(timer)
    }
  }, [lastRun, store])

  const integrityIssues = useMemo(() => inspectPlanIntegrity(plan, catalog), [plan, catalog])
  const corruptedMessage = draftCorrupted || integrityIssues[0]?.message || ''
  const planSafe = !corruptedMessage && Boolean(catalog)

  const node = plan.nodes.find((n) => n.id === selected)
  const roots = plan.nodes.filter(isSource)
  const connectedRoot = safeAncestors(plan, selected).find(isSource)
  const root = connectedRoot ?? roots[0]
  const dataset = datasets.find((d) => d.id === root?.config.dataset_id)
  const hasPerson = roots.some((n) => datasets.some((d) => d.id === n.config.dataset_id && d.person_related))
  const hasDatabaseInput = plan.nodes.some(isDatabaseInput)
  const dirty = isDraftDirty(current, saved)
  const editable =
    manage &&
    draftReady &&
    !draftUnavailable &&
    !conflict &&
    !corruptedMessage &&
    (!saved || saved.can_edit) &&
    (author || !saved?.definition.nodes.some((n) => n.type === 'python'))

  const catalogueVersions = useMemo(
    () =>
      query.data?.status === 200 ? Object.fromEntries(query.data.data.items.map((d) => [d.id, d.version])) : undefined,
    [query.data],
  )
  const versions = roots.every((n) => !n.config.dataset_id || catalogueVersions?.[n.config.dataset_id] !== undefined)
    ? catalogueVersions
    : undefined

  const action = useMutation({
    onError: (error) => {
      if (error instanceof ApiError) {
        const parsed = issueList.safeParse(error.detail?.issues)
        if (parsed.success) store.setState({ issues: parsed.data })
      }
    },
    mutationFn: async (task: () => Promise<void>) => {
      await task()
    },
  })

  const handleVersionsChanged = useCallback(() => {
    if (execution.running) {
      action.reset()
      const activeRun = store.getState().run
      if (activeRun?.state === 'running') {
        store.getState().stopRun(activeRun.id, 'cancelled')
      }
      void execution.cancel()
    }
    announce('数据集版本已更新，已中止在途运行并清理旧结果')
  }, [action, announce, execution, store])

  const drafts = useDraftSession(
    store,
    !!tenant && canRead && Boolean(catalog),
    editable,
    versions,
    dirty,
    execute,
    syncRouteCanvasId,
    effectiveCanvasId,
    { specs: catalog, onVersionsChanged: handleVersionsChanged },
  )

  // 切换租户或工作区前立即落盘防抖中的个人草稿；失败时暂停切换并交由界面确认。
  useEffect(
    () =>
      registerWorkspaceSwitchGuard(async () => {
        if (drafts.hasPendingWork()) {
          await drafts.flush()
        }
      }),
    [drafts],
  )

  const pending = planSafe ? plan.nodes.filter((n) => needsConfirmation(n, saved)) : []
  const changedCode =
    dirty &&
    planSafe &&
    plan.nodes.some(
      (n) =>
        (n.type === 'sql' || n.type === 'python') &&
        (!saved?.definition.nodes.some((old) => old.id === n.id) ||
          codeLineage(plan, parameters, n.id) !== codeLineage(saved.definition, saved.parameters ?? [], n.id)),
    )

  const outputs = node && catalog ? specs[node.type]?.outputs : undefined
  const port = outputs?.find((p) => p.name === current.port)?.name ?? outputs?.[0]?.name
  const key = port ? address(selected, port) : ''
  const diff = comparison && difference(plan, comparison.draft.plan)
  const ready = planSafe && plan.nodes.every((n) => Boolean(specs[n.type]))
  const info = connectedRoot && dataset && ready ? structure(plan, selected, datasets, known, specs, port) : undefined
  const problems = useMemo(() => (ready ? draftIssues(plan, specs, issues) : issues), [ready, issues, plan, specs])
  const selectedProblem = problems.find((i) => i.node_id === selected)
  const [modal, show] = useState<ModalState | null>(null)
  const busy = action.isPending || (manage && Boolean(catalog) && !draftReady && !draftError)

  const locateNode = useCallback(
    (nodeId: string) => {
      select(nodeId)
      requestReveal({ id: nodeId })
    },
    [select],
  )
  const flushDraft = useCallback(() => drafts.flush(), [drafts])
  const editorBlocked = busy || !!modal || !!draftError
  const bindingEditor = useMemo(
    () =>
      editable && ready && versions
        ? { store, specs, dataset, datasets, flush: flushDraft, blocked: editorBlocked }
        : undefined,
    [editable, ready, versions, store, specs, dataset, datasets, flushDraft, editorBlocked],
  )
  const bindingEvidence =
    execute &&
    versions &&
    !dirty &&
    !conflict &&
    !corruptedMessage &&
    !inputEdge &&
    !comparison &&
    lastRun?.state === 'succeeded' &&
    !lastRun.candidate &&
    key
      ? results[key]?.evidence
      : null
  const selectedResult = execute && lastRun?.state === 'succeeded' && !stale.has(selected) ? results[key] : undefined
  const isCandidateContext = dirty || !!lastRun?.candidate
  const isRunningContext = execution.running || lastRun?.state === 'running'
  const bindingProgress = execute ? progress : undefined
  const bindingPersonal = info?.personal
  const bindingGrouped = info?.grouped
  const bindingContext = useMemo(
    () =>
      !inputEdge && !comparison && !conflict && !corruptedMessage && versions && ready
        ? describeSelection({
            current,
            specs,
            port,
            problem: selectedProblem,
            candidate: isCandidateContext,
            running: isRunningContext,
            progress: bindingProgress ?? [],
            started: lastRun?.started,
            result: selectedResult,
            personal: bindingPersonal,
            grouped: bindingGrouped,
          })
        : undefined,
    [
      inputEdge,
      comparison,
      conflict,
      corruptedMessage,
      versions,
      ready,
      current,
      specs,
      port,
      selectedProblem,
      isCandidateContext,
      isRunningContext,
      bindingProgress,
      lastRun?.started,
      selectedResult,
      bindingPersonal,
      bindingGrouped,
    ],
  )

  useAnalysisBinding(tenant, saved?.id, bindingEvidence, bindingEditor, bindingContext, locateNode)

  const error = formatAnalysisActionError(action.error, planSafe ? plan : undefined, catalog)

  const close = () => {
    show(null)
    action.reset()
  }
  const common = { close, busy, error }

  const run = async (values: RunParameters, target?: string, output?: string) => {
    if (execution.cancelling) throw new Error('正在取消上一次运行，请稍候再试')
    const snapshot = store.getState()
    const item = snapshot.saved
    if (snapshot.draftCorrupted || inspectPlanIntegrity(snapshot.current.plan, catalog).length > 0)
      throw new Error('画布定义已损坏，请先恢复或丢弃草稿')
    if (snapshot.current.plan.nodes.some(isDatabaseInput)) throw new Error('请先双击数据库外表节点完成选表，再运行分析')
    if (savedPythonPending(item) || snapshot.current.plan.nodes.some((n) => needsConfirmation(n, item)))
      throw new Error('请先确认所有 Python 草稿')
    if (dirty && target && !versions) throw new Error('草稿依赖的数据集不可用，请重新打开')
    const candidate = dirty && target && output && versions
    if (!candidate && !item) throw new Error('请先选择要预览的端口')
    const ports = runPorts(snapshot.current.plan, { specs, datasets, schema: snapshot.schema }, target, output)
    show(null)
    // 运行值仅属于本次提交。预检期间换画布或重新提交后，旧文件不能用于执行。
    const submission = { canvasId: item?.id, values }
    const signature = JSON.stringify([snapshot.current.plan, snapshot.current.parameters, values])
    pendingRun.current = submission
    let prepared
    try {
      prepared = await excel.prepare(snapshot.current.plan, target, datasets, catalog)
      if (!prepared) return
      const latest = store.getState()
      const activePending = pendingRun.current
      if (
        activePending !== submission ||
        snapshot.revision !== latest.revision ||
        snapshot.saved !== latest.saved ||
        signature !== JSON.stringify([latest.current.plan, latest.current.parameters, activePending.values])
      )
        throw new Error('画布或参数已更改，请重新发起运行。')
    } finally {
      if (pendingRun.current === submission) pendingRun.current = null
    }
    let id: string | undefined
    announce(target ? '正在预览节点结果…' : '正在运行分析画布…')
    try {
      const result = await execution.start(
        snapshot.current.plan,
        target,
        (run_id, stream) => {
          id = run_id
          snapshot.beginRun(run_id, ports, !!candidate)
          if (candidate && target && output)
            return stream.preview({
              ...contentOf(snapshot.current, candidate, item),
              excel_inputs: prepared.excel_inputs,
              run_id,
              node_id: target,
              port: output,
              values,
            })
          if (!item) throw new Error('请先保存画布')
          return stream.execute(item.id, {
            excel_inputs: prepared.excel_inputs,
            run_id,
            version: item.version,
            node_id: target,
            port: output,
            parameters: values,
          })
        },
        snapshot.mergePort,
        prepared.run_id,
      )
      if (!id) return
      if (!result) {
        snapshot.stopRun(id, 'cancelled')
        announce('分析运行已取消')
        return
      }
      if (result.status?.run_id !== id) throw new Error('运行编号不一致')
      snapshot.finishRun(result.status, result.nodes)
      announce('分析运行已完成')
    } catch (err) {
      const status = GetAnalysisRun200Response.safeParse(err instanceof ApiError && err.detail?.status)
      if (id) snapshot.stopRun(id, 'failed', status.success && status.data.run_id === id ? status.data.nodes : [])
      announce('分析运行失败')
      if (err instanceof ApiError) throw err
      throw new Error('运行失败，请检查配置后重试。', { cause: err })
    }
  }

  const load = async (
    id: string,
    keep = false,
    start = false,
    options?: { abandon?: boolean; readDraft?: boolean },
  ) => {
    const readDraft = options?.readDraft ?? true
    const loadOptions = { preserveOfficial: start || keep, specs: catalog }
    const item = options?.abandon
      ? await drafts.abandonAndLoad(id, keep, readDraft, undefined, loadOptions)
      : await drafts.load(id, keep, readDraft, undefined, loadOptions)
    if (!item) return
    if (effectiveCanvasId !== id) syncRouteCanvasId(id)
    if (!keep) requestFit((n) => n + 1)
    setAddFeedback('')
    show(null)
    if (execute && start) {
      if (item.parameters?.length) show({ type: 'run' })
      else await run({})
    }
  }

  const replace = (item?: CanvasItem, start = false, abandon = false) => {
    action.mutate(async () => {
      if (!abandon && draftReady && !draftError && !corruptedMessage) await drafts.flush()
      if (item) {
        await load(item.id, false, start, { abandon })
        return
      }
      if (abandon) await drafts.abandonAndOpen(undefined, false, true, undefined, { specs: catalog })
      else await drafts.open(undefined, false, true, undefined, { specs: catalog })
      setAddFeedback('')
      syncRouteCanvasId()
      show(null)
    })
  }

  const requestOpen = (item?: CanvasItem, start = false) => {
    if (dirty || !!draftError || !!corruptedMessage) show({ type: 'replace', item, run: start })
    else replace(item, start)
  }

  const preview = (target?: string, output?: string, keepSelection = false) => {
    if (execution.cancelling) return
    if (target && !keepSelection) select(target, output)
    if (parameters.length) show({ type: 'run', target, port: output })
    else action.mutate(() => run({}, target, output))
  }

  const configure = (step: Step) => {
    if (!busy && planSafe) show({ type: 'edit', node: step })
  }

  const add = (spec: Spec, point?: Position, item?: DatasetItem) => {
    if (!editable || busy || plan.nodes.length >= 64 || !spec.can_add) return
    const attach =
      !point && !!node && !!info && !!port && spec.inputs.length > 0 && plan.edges.length < 128 && allowed(spec, info)
    const next = placeNode({ ...current, port: attach ? port : undefined }, spec, point, item)
    edit(next)
    if (!point) requestFit((n) => n + 1)
    const addedLabel = nodeDisplayName(next.plan, next.selected, specs)
    let notice: string
    if (spec.privacy === 'source' || spec.type === 'database_input') {
      notice = item ? `已添加数据来源「${addedLabel}」（${item.name}）` : `已添加数据来源「${addedLabel}」`
    } else if (attach) {
      const parentLabel = nodeDisplayName(next.plan, node.id, specs)
      const portLabel = specs[node.type]?.outputs.find((p) => p.name === port)?.label ?? port
      notice = `已添加「${addedLabel}」，并自动连接到「${parentLabel}」的「${portLabel}」端口`
    } else {
      notice = `已添加「${addedLabel}」（未自动连线，请手动连接上游端口）`
    }
    setAddFeedback(notice)
    announce(notice)
  }

  const hint = !execute
    ? '仅可查看结构，预览需要运行权限。'
    : execution.cancelling
      ? '正在取消上一次运行，请稍候。'
      : corruptedMessage
        ? corruptedMessage
        : conflict
          ? '请先处理版本冲突。'
          : savedPythonPending(saved)
            ? '正式版本还有未确认的 Python 代码，请先确认代码或正式保存修改。'
            : ready && problems[0]
              ? describeIssue(plan, specs, problems[0])
              : changedCode
                ? '请先正式保存代码和上游配置，确认 Python 后再预览。'
                : undefined

  const blocked =
    !!hint ||
    !versions ||
    !dataset ||
    !!pending.length ||
    busy ||
    execution.cancelling ||
    !!validationError ||
    !!draftError ||
    !!corruptedMessage ||
    hasDatabaseInput

  const saveDisabledReason = comparison
    ? '正在对比提案差异，请先返回草稿'
    : corruptedMessage
      ? '画布定义已损坏，请先恢复或丢弃草稿'
      : conflict
        ? '存在版本冲突，请先重新打开或丢弃草稿'
        : draftError
          ? '个人草稿同步失败，请先解决同步问题'
          : !root
            ? '请先添加数据来源'
            : hasDatabaseInput
              ? '请先双击数据库外表完成选表'
              : busy
                ? '正在处理当前操作，请稍候'
                : dirty && !sqlPending && plan.nodes.some((n) => n.type === 'sql')
                  ? '正在校验 SQL 节点，请稍候'
                  : undefined

  const runDisabledReason = execution.cancelling
    ? '正在取消上一次运行，请稍候'
    : comparison
      ? '正在对比提案差异，请先返回草稿'
      : corruptedMessage
        ? '画布定义已损坏，请先恢复或丢弃草稿'
        : conflict
          ? '存在版本冲突，请先处理冲突'
          : draftError
            ? '个人草稿同步失败，请先解决同步问题'
            : !saved
              ? '请先保存画布后再运行正式版'
              : dirty
                ? '存在未保存修改，请先保存画布再运行正式版'
                : savedPythonPending(saved) || pending.length > 0
                  ? '存在待确认的 Python 代码，请先核对确认'
                  : hasDatabaseInput
                    ? '请先双击数据库外表完成选表'
                    : ready && problems[0]
                      ? describeIssue(plan, specs, problems[0])
                      : changedCode
                        ? '代码或上游已变更，请先保存并确认'
                        : !versions || !dataset
                          ? '依赖的数据集尚未就绪'
                          : validationError
                            ? '列结构校验未通过，请先检查节点配置'
                            : busy
                              ? '正在处理当前操作，请稍候'
                              : undefined

  const visibleResults = execute && versions && !conflict && !corruptedMessage ? results : {}
  const catalogLoading = !tenant || !canRead || types.isPending
  const catalogFailed = !catalogLoading && (!source || types.isError)
  const affectedNodes = modal?.type === 'remove' ? affectedByRemoveBranch(plan, selected) : []
  const affectedDownstream = affectedNodes.filter((n) => n.id !== selected)

  if (catalogLoading) {
    return (
      <p role="status" className="p-4 text-sm text-muted">
        正在加载节点库…
      </p>
    )
  }

  const hasStatusBanners = Boolean(
    execution.warning ||
    conflict ||
    draftError ||
    validationError ||
    pendingDraft ||
    ((dirty || draftUnavailable) && draftReady && !corruptedMessage) ||
    (error && !modal) ||
    pending.length > 0 ||
    (addFeedback && !error && !corruptedMessage),
  )

  return (
    <div ref={observeWidth} className="flex h-[calc(100dvh-84px)] min-h-[620px] min-w-0 flex-col gap-2 text-sm">
      <div role="status" aria-live="polite" aria-atomic="true" className="sr-only">
        {liveMessage}
      </div>
      <header className="flex flex-wrap items-center gap-2 bg-surface pb-1">
        <div className="me-auto flex min-w-0 items-center gap-2">
          <Button
            size="sm"
            variant="outline"
            aria-controls="canvas-library"
            aria-expanded={!collapsed}
            aria-label={collapsed ? '展开节点库' : '收起节点库'}
            isDisabled={catalogFailed}
            onPress={() => {
              requestReveal(collapsed && narrow.current ? { id: (comparison?.draft ?? current).selected } : undefined)
              collapse(!collapsed)
            }}
          >
            {collapsed ? <PanelLeftOpen size={15} aria-hidden /> : <PanelLeftClose size={15} aria-hidden />}节点库
          </Button>
          <h1 className="truncate text-base font-semibold" title={saved?.name}>
            {saved?.name ?? '分析画布'}
          </h1>
          <span className="shrink-0 text-xs whitespace-nowrap text-muted">
            {corruptedMessage
              ? '定义异常'
              : dirty
                ? draftError
                  ? '未同步'
                  : draftStatus || '未保存'
                : pendingDraft
                  ? '正式版（含未恢复草稿）'
                  : saved
                    ? `版本 ${formatNumber(saved.version)}`
                    : '新建'}
          </span>
        </div>
        <div className="flex flex-wrap items-center gap-1">
          {manage && (
            <Button
              size="sm"
              variant="ghost"
              isDisabled={busy}
              onPress={() => {
                requestOpen()
              }}
            >
              <Plus size={15} aria-hidden />
              新建
            </Button>
          )}
          <Button
            size="sm"
            variant="outline"
            isDisabled={busy}
            onPress={() => {
              show({ type: 'library' })
            }}
          >
            <FolderOpen size={15} aria-hidden />
            画布与配方
          </Button>
          {editable && !catalogFailed && (
            <>
              <Button
                size="sm"
                variant="ghost"
                isIconOnly
                aria-label="撤销"
                isDisabled={busy || !past.length}
                onPress={() => {
                  setAddFeedback('')
                  undo()
                }}
              >
                <Undo2 size={16} aria-hidden />
              </Button>
              <Button
                size="sm"
                variant="ghost"
                isIconOnly
                aria-label="重做"
                isDisabled={busy || !future.length}
                onPress={() => {
                  setAddFeedback('')
                  redo()
                }}
              >
                <Redo2 size={16} aria-hidden />
              </Button>
              <Button
                size="sm"
                variant="outline"
                isDisabled={!root || busy || !planSafe}
                onPress={() => {
                  action.mutate(async () => {
                    edit({ ...current, plan: await layout(plan, specs, visibleResults) })
                    requestFit((n) => n + 1)
                    announce('已完成自动布局')
                  })
                }}
              >
                <LayoutDashboard size={15} aria-hidden />
                自动布局
              </Button>
              <Button
                size="sm"
                variant="outline"
                isDisabled={Boolean(saveDisabledReason)}
                aria-describedby={saveDisabledReason ? saveReasonId : undefined}
                onPress={() => {
                  show({ type: 'save' })
                }}
              >
                <Save size={15} aria-hidden />
                保存画布
              </Button>
            </>
          )}
          {execution.running ? (
            <Button
              size="sm"
              variant="outline"
              onPress={() => {
                action.reset()
                if (lastRun) store.getState().stopRun(lastRun.id, 'cancelled')
                announce('正在取消运行…')
                void execution.cancel()
              }}
            >
              取消运行
            </Button>
          ) : execution.cancelling ? (
            <Button size="sm" variant="outline" isDisabled isPending aria-describedby={runReasonId}>
              正在取消…
            </Button>
          ) : (
            execute &&
            !catalogFailed && (
              <Button
                size="sm"
                isDisabled={Boolean(runDisabledReason)}
                aria-describedby={runDisabledReason ? runReasonId : undefined}
                onPress={() => {
                  preview()
                }}
              >
                <Play size={14} aria-hidden />
                运行画布
              </Button>
            )
          )}
        </div>
        {!catalogFailed &&
          ((editable && saveDisabledReason) || (execute && !execution.running && runDisabledReason)) && (
            <div className="flex w-full flex-wrap items-center justify-end gap-x-4 gap-y-1 text-xs text-muted">
              {editable && saveDisabledReason && <span id={saveReasonId}>保存不可用：{saveDisabledReason}</span>}
              {execute && !execution.running && runDisabledReason && (
                <span id={runReasonId}>运行不可用：{runDisabledReason}</span>
              )}
            </div>
          )}
      </header>

      {busy && !modal && (
        <p role="status" className="sr-only">
          {execution.running ? '正在运行分析…' : '正在处理…'}
        </p>
      )}

      {hasStatusBanners && (
        <div
          role="region"
          aria-label="画布状态"
          className="grid max-h-36 shrink-0 gap-1.5 overflow-y-auto overscroll-contain rounded-md border border-separator bg-surface-secondary/50 p-2 text-xs"
        >
          {execution.warning && (
            <p role="alert" className="rounded-md bg-warning-soft px-2.5 py-1.5 text-warning-soft-foreground">
              {execution.warning}
            </p>
          )}
          {(conflict || draftError || validationError) && (
            <div
              role="alert"
              className="flex flex-wrap items-center gap-2 rounded-md bg-warning-soft px-2.5 py-1.5 text-warning-soft-foreground"
            >
              <span>
                {conflict ? '正式画布或数据集已更新。已保留原草稿，不能覆盖新版本。' : draftError || validationError}
              </span>
              {draftError && !draftConflictError && (
                <Button
                  size="sm"
                  variant="outline"
                  onPress={() => {
                    store.setState({ draftError: '', draftConflictError: false })
                  }}
                >
                  重试同步
                </Button>
              )}
              <Button
                size="sm"
                variant="outline"
                onPress={() => {
                  if (!draftReady) {
                    store.setState({ draftError: '', draftConflictError: false })
                    return
                  }
                  action.mutate(async () => {
                    if (saved) await load(saved.id, false, false, { abandon: true })
                    else await drafts.abandonAndOpen(undefined, false, true, undefined, { specs: catalog })
                  })
                }}
              >
                重新打开
              </Button>
              {draftConflictError && draftReady && (
                <Button
                  size="sm"
                  variant="outline"
                  onPress={() => {
                    show({ type: 'discard' })
                  }}
                >
                  丢弃个人草稿
                </Button>
              )}
            </div>
          )}
          {pendingDraft && !corruptedMessage && (
            <div
              role="status"
              className="flex flex-wrap items-center gap-2 rounded-md bg-accent-soft px-2.5 py-1.5 text-accent-soft-foreground"
            >
              <span>
                {pendingDraft.unavailable
                  ? '当前查看正式版本。检测到一份已失效的个人草稿，丢弃不会影响正式版本。'
                  : '当前运行并查看正式版本。检测到您有一份未恢复的个人草稿。'}
              </span>
              {!pendingDraft.unavailable && (
                <Button
                  size="sm"
                  variant="outline"
                  isDisabled={busy}
                  onPress={() => {
                    drafts.restorePendingDraft(catalog)
                    announce('已恢复个人草稿')
                  }}
                >
                  恢复个人草稿
                </Button>
              )}
              <Button
                size="sm"
                variant="ghost"
                isDisabled={busy}
                onPress={() => {
                  show({ type: 'discard' })
                }}
              >
                丢弃个人草稿
              </Button>
            </div>
          )}
          {(dirty || conflict || draftUnavailable) && draftReady && !corruptedMessage && (
            <div className="flex flex-wrap items-center gap-2 px-1 text-muted">
              {draftUnavailable ? (
                <span role="alert" className="text-foreground">
                  个人草稿依赖的数据集或权限已不可用。
                  {saved ? '当前显示正式版本。丢弃草稿不会修改正式版本。' : '丢弃草稿后可重新创建画布。'}
                </span>
              ) : (
                <span role="status">仅本人可见。正式保存后协作者才能查看更新。</span>
              )}
              <Button
                size="sm"
                variant="ghost"
                isDisabled={busy}
                onPress={() => {
                  show({ type: 'discard' })
                }}
              >
                {draftUnavailable && !saved ? '丢弃草稿并重新开始' : '丢弃个人草稿'}
              </Button>
            </div>
          )}
          {error && !modal && (
            <div
              role="alert"
              className="flex flex-wrap items-center gap-2 rounded-md bg-danger-soft px-2.5 py-1.5 text-danger-soft-foreground"
            >
              <span>{error}</span>
              {failed && (
                <Button
                  size="sm"
                  variant="ghost"
                  onPress={() => {
                    locateNode(failed.node_id)
                  }}
                >
                  查看失败节点 · {nodeDisplayName(plan, failed.node_id, specs)}
                </Button>
              )}
            </div>
          )}
          {pending.length > 0 && (
            <div className="flex flex-wrap items-center gap-2 rounded-md bg-warning-soft px-2.5 py-1.5 text-warning-soft-foreground">
              <span>Python 代码待确认，画布暂不能运行。</span>
              {pending.map((n) => (
                <Button
                  key={n.id}
                  size="sm"
                  variant="outline"
                  onPress={() => {
                    locateNode(n.id)
                    if (author && saved?.can_edit && !dirty) show({ type: 'confirm' })
                    else configure(n)
                  }}
                >
                  {author && saved?.can_edit && !dirty ? '核对并确认' : '查看代码'} ·{' '}
                  {nodeDisplayName(plan, n.id, specs)}
                </Button>
              ))}
            </div>
          )}
          {addFeedback && !error && !corruptedMessage && (
            <div className="flex items-center justify-between gap-2 px-1 text-muted">
              <span>{addFeedback}</span>
              <Button
                size="sm"
                variant="ghost"
                className="h-auto px-1.5 py-0.5 text-xs"
                onPress={() => {
                  setAddFeedback('')
                }}
              >
                关闭提示
              </Button>
            </div>
          )}
        </div>
      )}

      {catalogFailed ? (
        <section
          role="alert"
          aria-label="节点目录不可用"
          className="flex min-h-0 flex-1 flex-col items-center justify-center gap-3 rounded-lg border border-separator bg-surface p-6 text-center"
        >
          <p className="text-base font-semibold text-foreground">节点目录不可用</p>
          <p className="max-w-md text-sm text-muted">无法加载分析节点目录，请重试加载或打开其他已保存画布。</p>
          <div className="flex flex-wrap justify-center gap-2">
            <Button
              size="sm"
              variant="primary"
              onPress={() => {
                void types.refetch()
              }}
            >
              <RotateCcw size={14} aria-hidden />
              重新加载节点目录
            </Button>
            <Button
              size="sm"
              variant="outline"
              onPress={() => {
                show({ type: 'library' })
              }}
            >
              打开其他画布
            </Button>
          </div>
        </section>
      ) : (
        <Workbench
          dock={
            <ResultDock
              draft={comparison || !ready ? { ...current, selected: '' } : current}
              specs={specs}
              datasets={datasets}
              schema={versions ? known : {}}
              results={visibleResults}
              inputEdge={inputEdge}
              inspectInput={inspectInput}
              select={select}
              locateNode={locateNode}
              preview={(target, output) => {
                preview(target, output, !!inputEdge)
              }}
              progress={progress}
              stale={stale}
              running={execution.running}
              runPorts={lastRun?.ports}
              failure={lastRun?.state === 'failed' || lastRun?.state === 'cancelled' ? lastRun.state : undefined}
              disabled={blocked}
              candidate={lastRun?.candidate}
              hint={hint}
            />
          }
        >
          <div className="flex min-h-0 min-w-0 flex-1 flex-col @min-[640px]:flex-row">
            <aside
              id="canvas-library"
              aria-label="节点库"
              className={`${collapsed ? 'hidden' : 'flex'} max-h-40 min-h-0 min-w-0 shrink-0 flex-col gap-2 overflow-x-hidden overflow-y-auto overscroll-contain border-b border-separator bg-surface p-3 @min-[640px]:max-h-none @min-[640px]:w-[216px] @min-[640px]:border-e @min-[640px]:border-b-0`}
            >
              <h2 className="text-xs font-semibold text-muted">数据来源</h2>
              {roots.map((entry) => {
                const item = datasets.find((d) => d.id === entry.config.dataset_id)
                const entryLabel = isDatabaseInput(entry)
                  ? '数据库外表 · 待选表'
                  : item?.name
                    ? `${entry.type === 'excel' ? 'Excel · ' : ''}${item.name}`
                    : unconfigured(entry)
                      ? `${nodeDisplayName(plan, entry.id, specs)}（待选）`
                      : '数据集不可用'
                return (
                  <Button
                    key={entry.id}
                    size="sm"
                    variant={entry.id === selected ? 'secondary' : 'ghost'}
                    aria-pressed={entry.id === selected}
                    className="grid h-auto w-full min-w-0 grid-cols-[1.5rem_minmax(0,1fr)_1rem] items-center gap-2 px-1.5 py-1.5 text-start"
                    onPress={() => {
                      locateNode(entry.id)
                    }}
                  >
                    <span className="grid size-6 shrink-0 place-items-center rounded-sm bg-accent-soft">
                      <SourceEntryIcon entry={entry} />
                    </span>
                    <span className="min-w-0 truncate text-sm" title={entryLabel}>
                      {entryLabel}
                    </span>
                    <Crosshair size={13} className="shrink-0 text-muted" aria-hidden />
                  </Button>
                )
              })}
              {(editable || !root) && source && (
                <ProSelect
                  aria-label={source.label}
                  searchable
                  placeholder={root ? '添加数据集' : '选择数据集'}
                  disabled={!editable || !source.can_add || busy || plan.nodes.length >= 64}
                  value=""
                  options={datasets
                    .filter((d) => !d.person_related || !hasPerson)
                    .map((d) => ({ label: d.name, value: d.id }))}
                  onChange={(id) => {
                    const d = datasets.find((v) => v.id === id)
                    if (d) add(source, undefined, d)
                  }}
                />
              )}
              {query.isError ? (
                <p role="alert" className="text-xs text-danger">
                  数据集加载失败
                </p>
              ) : (
                !datasets.length &&
                !query.isLoading && <p className="text-xs text-muted">暂无可用数据集，请联系管理员授权。</p>
              )}
              <NodeLibrary specs={specs} add={add} disabled={busy || !editable || plan.nodes.length >= 64} />
            </aside>
            <section aria-label="分析计划" className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden bg-surface">
              {corruptedMessage ? (
                <div role="alert" className="flex flex-1 flex-col items-center justify-center gap-3 p-6 text-center">
                  <h2 className="text-base font-semibold text-foreground">当前画布或草稿无法安全渲染</h2>
                  <p className="max-w-md text-sm text-muted">{corruptedMessage}</p>
                  <div className="flex flex-wrap justify-center gap-2">
                    {draftReady && (
                      <Button
                        variant="danger"
                        size="sm"
                        isDisabled={busy}
                        onPress={() => {
                          show({ type: 'discard' })
                        }}
                      >
                        丢弃损坏草稿
                      </Button>
                    )}
                    <Button
                      variant="outline"
                      size="sm"
                      isDisabled={busy}
                      onPress={() => {
                        show({ type: 'library' })
                      }}
                    >
                      打开其他画布
                    </Button>
                    {manage && (
                      <Button
                        variant="outline"
                        size="sm"
                        isDisabled={busy}
                        onPress={() => {
                          requestOpen()
                        }}
                      >
                        新建画布
                      </Button>
                    )}
                  </div>
                </div>
              ) : (
                <>
                  {branch && !comparison && (
                    <div className="flex flex-wrap items-center justify-between gap-2 border-b border-separator p-2 text-xs">
                      <span>已保留提案分支（仅本次编辑）</span>
                      <div className="flex items-center gap-1">
                        <Button
                          size="sm"
                          variant="outline"
                          onPress={() => {
                            store.setState({ comparison: branch })
                          }}
                        >
                          对比分支
                        </Button>
                        <Button
                          size="sm"
                          variant="ghost"
                          onPress={() => {
                            store.setState({ branch: undefined })
                          }}
                        >
                          移除分支
                        </Button>
                      </div>
                    </div>
                  )}
                  {comparison && diff ? (
                    <>
                      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-separator p-2 text-xs">
                        <strong>{comparison === branch ? '分支对比' : '提案差异'}</strong>
                        <span>仅预览，当前草稿未改变</span>
                        <Button
                          size="sm"
                          variant="outline"
                          onPress={() => {
                            store.setState({ comparison: undefined })
                          }}
                        >
                          返回草稿
                        </Button>
                      </div>
                      <div className="relative min-h-0 flex-1">
                        <div className="absolute inset-0">
                          <CanvasGraph
                            key={comparison.proposalId}
                            specs={specs}
                            draft={{ ...comparison.draft, plan: diff.plan }}
                            fitRequest={fitRequest}
                            revealRequest={revealRequest}
                            diff={diff}
                            results={{}}
                            progress={[]}
                            disabled
                            edit={() => {}}
                            select={() => {}}
                            datasets={datasets}
                            schema={{}}
                            issues={[]}
                            drop={() => {}}
                            configure={() => {}}
                          />
                        </div>
                      </div>
                    </>
                  ) : node ? (
                    <>
                      <div className="flex flex-wrap items-center gap-2 border-b border-separator p-2">
                        <span className="me-auto flex min-w-0 items-center gap-1.5 text-xs text-muted">
                          <GitBranch size={15} className="shrink-0" aria-hidden />
                          <span className="min-w-0 truncate">
                            {selectedProblem
                              ? describeIssue(plan, specs, selectedProblem)
                              : `从「${nodeDisplayName(plan, node.id, specs)}」添加分支`}
                          </span>
                        </span>
                        {outputs &&
                          outputs.length > 1 &&
                          outputs.map((p) => (
                            <Button
                              key={p.name}
                              size="sm"
                              variant={port === p.name ? 'secondary' : 'ghost'}
                              aria-pressed={port === p.name}
                              onPress={() => {
                                select(selected, p.name)
                              }}
                            >
                              {p.label}
                            </Button>
                          ))}
                        <Button
                          variant="ghost"
                          size="sm"
                          aria-label={`定位${nodeDisplayName(plan, node.id, specs)}`}
                          onPress={() => {
                            locateNode(node.id)
                          }}
                        >
                          <Crosshair size={14} aria-hidden />
                          定位节点
                        </Button>
                        <Button
                          variant="outline"
                          size="sm"
                          isDisabled={busy}
                          onPress={() => {
                            configure(node)
                          }}
                        >
                          {editable ? '配置节点' : '查看节点'}
                        </Button>
                        {editable && (
                          <Button
                            size="sm"
                            variant="ghost"
                            className="text-danger"
                            isDisabled={busy}
                            onPress={() => {
                              show({ type: 'remove' })
                            }}
                          >
                            删除分支
                          </Button>
                        )}
                      </div>
                      <div className="relative min-h-0 flex-1">
                        <div className="absolute inset-0">
                          <CanvasGraph
                            specs={specs}
                            draft={current}
                            fitRequest={fitRequest}
                            revealRequest={revealRequest}
                            saved={saved}
                            sqlPending={sqlPending}
                            results={visibleResults}
                            stale={stale}
                            progress={progress}
                            disabled={busy || !editable}
                            edit={edit}
                            select={select}
                            datasets={datasets}
                            schema={known}
                            preview={blocked ? undefined : preview}
                            issues={problems}
                            drop={add}
                            configure={configure}
                            onAnnounce={announce}
                          />
                        </div>
                      </div>
                    </>
                  ) : (
                    <div
                      className="flex flex-1 flex-col items-center justify-center gap-3 p-4 text-center"
                      onDragOver={(event) => {
                        if (editable && event.dataTransfer.types.includes('application/x-canvas-node'))
                          event.preventDefault()
                      }}
                      onDrop={(event) => {
                        event.preventDefault()
                        const spec = specs[event.dataTransfer.getData('application/x-canvas-node')]
                        if (!spec) return
                        const bounds = event.currentTarget.getBoundingClientRect()
                        add(spec, { x: event.clientX - bounds.left, y: event.clientY - bounds.top })
                      }}
                    >
                      <GitBranch size={32} className="text-link" aria-hidden />
                      <h2 className="text-base font-semibold">从一个数据集开始分析</h2>
                      <p className="max-w-md text-muted">
                        {editable
                          ? '选择数据集或拖入空白数据源。拖入节点后，先连线，再双击配置。'
                          : '打开已获授权的画布或配方，按你的数据权限运行。'}
                      </p>
                      {editable && source?.can_add && collapsed && (
                        <div className="w-full max-w-xs text-start">
                          <ProSelect
                            aria-label="选择数据集开始分析"
                            searchable
                            placeholder="选择数据集开始分析"
                            disabled={busy || !datasets.length}
                            value=""
                            options={datasets.map((d) => ({ label: d.name, value: d.id }))}
                            onChange={(id) => {
                              const d = datasets.find((v) => v.id === id)
                              if (d) add(source, undefined, d)
                            }}
                          />
                        </div>
                      )}
                      <div className="flex flex-wrap justify-center gap-2">
                        {editable && source?.can_add && collapsed && (
                          <Button
                            variant="secondary"
                            isDisabled={busy}
                            onPress={() => {
                              add(source)
                            }}
                          >
                            添加空白数据源
                          </Button>
                        )}
                        <Button
                          variant="outline"
                          onPress={() => {
                            show({ type: 'library' })
                          }}
                        >
                          打开已保存画布
                        </Button>
                      </div>
                    </div>
                  )}
                </>
              )}
            </section>
          </div>
        </Workbench>
      )}

      {modal?.type === 'edit' && planSafe && (
        <NodeEditor
          specs={specs}
          draft={current}
          initial={modal.node}
          assistant={
            can('ai:assistant:use') && !draftError && tenant && versions
              ? {
                  sessionManager,
                  tenant,
                  editor: { store, specs, dataset, datasets, flush: () => drafts.flush(), blocked: busy },
                }
              : undefined
          }
          issues={problems.filter((i) => i.node_id === modal.node.id)}
          dataset={dataset}
          datasets={datasets}
          schema={known}
          results={visibleResults}
          close={close}
          pending={needsConfirmation(modal.node, saved)}
          readOnly={!editable || (modal.node.type === 'python' && !author)}
          apply={(next, proposal, options) => {
            edit(next, proposal)
            if (!options?.keepOpen) close()
          }}
        />
      )}
      {modal?.type === 'remove' && node && (
        <Dialog
          {...common}
          title={affectedDownstream.length > 0 ? '删除分支' : '删除节点'}
          action={affectedDownstream.length > 0 ? '删除整条分支' : '删除节点'}
          danger
          secondaryAction={
            affectedDownstream.length > 0
              ? {
                  label: '仅删此节点',
                  variant: 'outline',
                  onPress: () => {
                    const removedName = nodeDisplayName(plan, node.id, specs)
                    edit(removeNodeOnly(current))
                    announce(`已删除节点「${removedName}」，下游节点已保留为待连线`)
                    close()
                  },
                }
              : undefined
          }
          submit={() => {
            const removedCount = affectedNodes.length
            edit(removeBranch(current))
            announce(`已删除 ${formatNumber(removedCount)} 个节点，可通过撤销恢复`)
            close()
          }}
        >
          <p>
            即将删除节点「{nodeDisplayName(plan, node.id, specs)}」
            {affectedDownstream.length > 0
              ? `及仅依赖此分支的 ${formatNumber(affectedDownstream.length)} 个下游节点`
              : ''}
            。删除后可通过「撤销」恢复。
          </p>
          {affectedDownstream.length > 0 && (
            <div className="grid gap-1 rounded-md border border-separator bg-surface-secondary p-2.5 text-xs">
              <p className="font-medium text-foreground">将一并删除的下游节点：</p>
              <ul className="list-disc space-y-0.5 ps-4 text-muted">
                {affectedDownstream.map((step) => (
                  <li key={step.id}>{nodeDisplayName(plan, step.id, specs)}</li>
                ))}
              </ul>
              <p className="mt-1 text-muted">也可选择「仅删此节点」，保留上述下游节点为待连线状态。</p>
            </div>
          )}
        </Dialog>
      )}
      {modal?.type === 'discard' && (
        <Dialog
          {...common}
          title="丢弃个人草稿？"
          action="丢弃草稿"
          danger
          submit={() => {
            action.mutate(async () => {
              await drafts.discard()
              setAddFeedback('')
              show(null)
              announce('已丢弃个人草稿')
            })
          }}
        >
          未正式保存的修改将被删除，无法撤销。
        </Dialog>
      )}
      {modal?.type === 'replace' && (
        <Dialog
          {...common}
          title={
            draftError || corruptedMessage
              ? modal.item
                ? '放弃未同步修改并切换？'
                : '放弃未同步修改并新建？'
              : '切换画布？'
          }
          action={draftError || corruptedMessage ? '放弃修改并继续' : '继续切换'}
          danger={Boolean(draftError || corruptedMessage)}
          submit={() => {
            replace(modal.item, modal.run, Boolean(draftError || corruptedMessage))
          }}
        >
          {draftError || corruptedMessage
            ? '当前存在未同步或已损坏的个人草稿修改。继续操作将放弃这些未同步修改，且无法撤销。'
            : '个人草稿会保留，切换后将清空本次撤销历史。'}
        </Dialog>
      )}
      {modal?.type === 'library' && (
        <Library
          {...common}
          tenant={tenant}
          manage={manage}
          execute={execute}
          load={requestOpen}
          share={(item) => {
            show({ type: 'share', item })
          }}
          remove={(item) => {
            show({ type: 'delete', item })
          }}
        />
      )}
      {modal?.type === 'save' && (
        <SaveDialog
          {...common}
          item={saved}
          plan={plan}
          specs={specs}
          parameters={parameters}
          sql={plan.nodes.filter((n) => n.type === 'sql').filter((n) => sqlPending?.includes(n.id))}
          submit={(name, is_recipe, confirmed) => {
            action.mutate(async () => {
              const issue = validateDraft(current, specs)
              if (issue) throw new Error(issue)
              const draft_revision = await drafts.flush()
              const response = await saveAnalysisCanvas({
                sql_confirmations: Object.fromEntries(
                  await Promise.all(confirmed.map(async (n) => [n.id, await codeDigest(n.config.sql)] as const)),
                ),
                proposal_id: proposalId,
                draft_revision,
                id: saved?.id,
                version: saved?.version,
                name,
                is_recipe,
                parameters,
                definition: plan,
              })
              if (response.status !== 200) throw new Error('保存失败')
              await load(response.data.id, true, false, { readDraft: false })
              announce('画布已正式保存')
            })
          }}
        />
      )}
      {excel.dialog}
      {modal?.type === 'run' && (
        <RunDialog
          {...common}
          parameters={parameters}
          submit={(values) => {
            action.mutate(() => run(values, modal.target, modal.port))
          }}
        />
      )}
      {modal?.type === 'share' && (
        <ShareDialog
          {...common}
          item={modal.item}
          submit={(grants) => {
            action.mutate(async () => {
              const item = modal.item
              const changed = await grantAnalysisCanvas(item.id, { version: item.version, grants })
              if (changed.status !== 200) throw new Error('授权保存失败')
              if (saved?.id === item.id) {
                if (!dirty) await load(item.id, true, false, { readDraft: true })
                else if (saved.version === item.version) {
                  store.getState().clearRun()
                  store.setState({ saved: { ...saved, version: changed.data.version, grants } })
                }
              }
              show(null)
            })
          }}
        />
      )}
      {modal?.type === 'delete' && (
        <Dialog
          {...common}
          title="删除画布"
          action="确认删除"
          danger
          submit={() => {
            action.mutate(async () => {
              await deleteAnalysisCanvas(modal.item.id, { version: modal.item.version })
              if (saved?.id === modal.item.id) {
                await drafts.abandonAndOpen(undefined, false, true, undefined, { specs: catalog })
                syncRouteCanvasId()
              }
              show(null)
            })
          }}
        >
          删除「{modal.item.name}」和协作者授权？
          {saved?.id === modal.item.id && dirty ? '本次未保存的修改也会丢失。' : ''}此操作无法撤销。
        </Dialog>
      )}
      {modal?.type === 'confirm' && !dirty && saved && node?.type === 'python' && (
        <PythonConfirmation
          {...common}
          author={author}
          item={saved}
          node={node}
          specs={specs}
          submit={() => {
            action.mutate(async () => {
              await confirmAnalysisPython(saved.id, node.id, {
                version: saved.version,
                code_sha256: await codeDigest(node.config.code),
              })
              await load(saved.id, true, false, { readDraft: true })
              announce('Python 代码已确认')
            })
          }}
        />
      )}
    </div>
  )
}
