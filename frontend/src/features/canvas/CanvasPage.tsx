import { Button, Chip, Spinner } from '@heroui/react'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import {
  Compass,
  Crosshair,
  Database,
  Eye,
  FileCheck2,
  FileSpreadsheet,
  GitBranch,
  Pause,
  Play,
  RotateCcw,
  Square,
  Table2,
  TableProperties,
  X,
} from 'lucide-react'
import { lazy, Suspense, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { useStore } from 'zustand'
import type {
  AnalysisProjectItem,
  CanvasItem,
  ChartConfig,
  DatasetItem,
  Plan,
  Position,
  RunParameters,
  Scalar,
  SubflowItem,
} from '@/api/generated/model'
import {
  confirmAnalysisPython,
  deleteAnalysisCanvas,
  getAnalysisCanvas,
  getListAnalysisCanvasRunsQueryKey,
  getListAnalysisDatasetsQueryKey,
  getListAnalysisNodeTypesQueryKey,
  getListAnalysisProjectsQueryKey,
  saveAnalysisCanvas,
  useListAnalysisCanvasRuns,
  useListAnalysisDatasets,
  useListAnalysisNodeTypes,
  useListAnalysisProjects,
} from '@/api/generated/react-query/analysis/analysis'
import { GetAnalysisRun200Response } from '@/api/generated/zod/analysis/analysis.zod'
import { canEnableChartSelection, type ChartBranchSelection } from '@/components/charts/chart-interactions'
import { hasPermission } from '@/components/common/Can'
import {
  buildSessionActorKey,
  clearPendingCanvasBranchHandoff,
  consumePendingCanvasBranchHandoff,
} from '@/features/analysis-deliverables/utils/canvas-branch-handoff'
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
import { buildAutonomousNodeProgress, extractWorkingPlan, type AutonomousLivePreviewState } from './autonomousStream'
import { BranchCompareDrawer, type BranchCompareOption } from './BranchCompareDrawer'
import { CanvasBanners } from './CanvasBanners'
import { CanvasGraph, layout } from './CanvasGraph'
import { CanvasHeader, ShortcutsDialog } from './CanvasHeader'
import {
  CanvasPanelResizer,
  DEFAULT_LEFT_PANEL_WIDTH,
  DEFAULT_RIGHT_PANEL_WIDTH,
  loadCanvasPanelWidths,
  MIN_LEFT_PANEL_WIDTH,
  MIN_RIGHT_PANEL_WIDTH,
  resolveEffectivePanelWidths,
  saveCanvasPanelWidths,
} from './CanvasPanelResizer'
import { CommandPalette } from './CommandPalette'
import { formatShortcut, isEditableShortcutTarget, type CanvasCommandMap } from './commands'
import {
  INITIAL_CRDT_SESSION_STATE,
  type CrdtCursorPoint,
  type CrdtSessionHandle,
  type CrdtSessionState,
} from './crdt-collab-types'
import { Dialog } from './Dialogs'
import { contentOf, useDraftSession } from './drafts'
import { useExcelPreflight } from './ExcelPreflight'
import { InternalShareModal } from '@/features/analysis-deliverables/InternalShareModal'
import { Library, RunDialog, SaveDialog } from './Library'
import {
  address,
  affectedByRemoveBranch,
  canonical,
  cloneBranchAsComparison,
  codeLineage,
  createWorkspace,
  describeIssue,
  draftIssues,
  duplicateNodes,
  excelColumnsOf,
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
  requiredParametersForNode,
  resolveAutoDensityByZoom,
  runPorts,
  safeAncestors,
  savedPythonPending,
  sourceConfigured,
  structure,
  unconfigured,
  updateNode,
  validateDraft,
  type CanvasDensity,
  type CanvasDensityPreference,
  type PortRunSnapshot,
  type Step,
} from './model'
import { ExportModal } from './ExportModal'
import { NodeCommentsPanel, type NodeCommentCountsSummary } from './NodeCommentsPanel'
import { NodeEditor } from './NodeEditor'
import { NodeInspector, type InspectorTab } from './NodeInspector'
import { NodeLibrary } from './NodeLibrary'
import { difference } from './proposal'
import { codeDigest, PythonConfirmation } from './PythonConfirmation'
import { ResultDock, Workbench } from './ResultDock'
import { buildExecuteCanvasBody, DEFAULT_USE_CACHE, useCanvasRun } from './run'
import { SaveDerivedModal } from './SaveDerivedModal'
import { allowed, catalogue, incompatibleInputReason, type Spec } from './schema'
import { buildSubflowConfigFromItem, SubflowModal, type SubflowInsertOptions } from './SubflowModal'
import { VersionHistoryDrawer } from './VersionHistoryDrawer'

const AnalysisChatPanel = lazy(() => import('@/features/ai/components/AnalysisChatPanel'))
const AutonomousExploreDrawer = lazy(() => import('./AutonomousExploreDrawer'))
const ModelAccessRecordsModal = lazy(() => import('./ModelAccessRecordsModal'))
const CollabPresenceBar = lazy(() => import('./CollabPresenceBar').then((m) => ({ default: m.CollabPresenceBar })))
const CanvasConflictMergeModal = lazy(() => import('./CanvasConflictMergeModal'))
const DeliverableReviewsDrawer = lazy(() => import('@/features/analysis-deliverables/DeliverableReviewsDrawer'))
const ManualTableBuilderModal = lazy(() =>
  import('./ManualTableBuilderModal').then((m) => ({ default: m.ManualTableBuilderModal })),
)

type ModalState =
  | {
      type:
        | 'library'
        | 'confirm'
        | 'discard'
        | 'shortcuts'
        | 'palette'
        | 'version_history'
        | 'autonomous_explore'
        | 'conflict_merge'
        | 'deliverable_review'
    }
  | { type: 'branch_compare'; initialLeftKey?: string }
  | { type: 'subflow'; replaceNodeId?: string }
  | { type: 'manual_table'; targetNodeId?: string }
  | { type: 'save'; saveAsNew?: boolean; runAfterSave?: boolean }
  | { type: 'remove'; nodeId: string }
  | { type: 'edit'; node: Step }
  | { type: 'export'; nodeId: string; port: string }
  | { type: 'save_derived'; nodeId: string; port: string }
  | { type: 'run'; target?: string; port?: string }
  | { type: 'delete' | 'share'; item: CanvasItem }
  | { type: 'replace'; item?: CanvasItem; run: boolean }

interface CanvasPageProps {
  initialCanvasId?: string
  initialDatasetId?: string
  initialProjectId?: string
  autoRun?: boolean
  onBackToHub?: () => void
  onCanvasChange: (id?: string) => void
}

const EMPTY_DATASETS: DatasetItem[] = []
const EMPTY_PROJECTS: AnalysisProjectItem[] = []
const EMPTY_VERSIONS: Record<string, number> = {}
const EMPTY_COMMENT_COUNTS: NodeCommentCountsSummary = {
  total: 0,
  unresolved: 0,
  countsByNode: {},
  unresolvedByNode: {},
}

// 一次性内存传递：403/404 失效画布路由从 $canvasId 切往 /analysis/canvas/new 重新挂载时，
// 按租户与会话代次隔离保留提示，跨租户/跨会话自动失效，绝不写入 URL 或 localStorage。
const pendingStaleCanvasNotice = new WeakMap<
  typeof sessionManager,
  { tenantId: string; sessionVersion: number; canvasId: string }
>()

function SourceEntryIcon({ entry }: { entry: Step }) {
  if (entry.type === 'excel')
    return <FileSpreadsheet size={13} className="shrink-0 text-[var(--chart-1)]" aria-hidden />
  if (isDatabaseInput(entry))
    return <TableProperties size={13} className="shrink-0 text-[var(--chart-1)]" aria-hidden />
  return <Database size={13} className="shrink-0 text-[var(--chart-1)]" aria-hidden />
}

export function resolveExpectedRunVersions(
  plan: Plan,
  datasets: readonly DatasetItem[],
): {
  expected_dataset_versions?: Record<string, number>
  expected_input_versions?: Record<string, number>
} {
  const expectedDatasetVersions: Record<string, number> = {}
  const expectedInputVersions: Record<string, number> = {}
  for (const step of plan.nodes) {
    if (step.type !== 'dataset' || !step.config.dataset_id) continue
    const matchedDs = datasets.find((d) => d.id === step.config.dataset_id)
    if (!matchedDs) {
      // 目录缺少任意引用数据集时必须整组省略 expected_*，禁止提交不完整版本映射
      return {}
    }
    expectedDatasetVersions[matchedDs.id] = matchedDs.version
    if (matchedDs.input_version != null) {
      expectedInputVersions[matchedDs.id] = matchedDs.input_version
    }
  }
  return {
    ...(Object.keys(expectedDatasetVersions).length > 0 ? { expected_dataset_versions: expectedDatasetVersions } : {}),
    ...(Object.keys(expectedInputVersions).length > 0 ? { expected_input_versions: expectedInputVersions } : {}),
  }
}

export function CanvasPage({
  initialCanvasId,
  initialDatasetId,
  initialProjectId,
  autoRun = false,
  onBackToHub,
  onCanvasChange,
}: CanvasPageProps) {
  const session = useStore(sessionManager.store, (s) => s.session)
  const sessionVersion = useStore(sessionManager.store, (s) => s.sessionVersion)
  const tenant = session?.tenant?.tenant_id ?? null
  const accountId = session?.account.account_id ?? null
  const queryClient = useQueryClient()
  const can = (code: string) => hasPermission(session?.permissions, code)
  const canRead = can('analysis:canvas:read')
  const canReadDatasets = can('analysis:dataset:read')
  const manage = can('analysis:canvas:manage')
  const execute = can('analysis:canvas:execute')
  const author = can('analysis:python:author')

  const { effectiveCanvasId, staleCrossTenant } = useMemo(
    () => resolveScopedCanvasId(sessionManager, tenant, initialCanvasId),
    [tenant, initialCanvasId],
  )
  const [staleRejectedCanvasId, setStaleRejectedCanvasId] = useState<string | null>(() => {
    if (effectiveCanvasId || !tenant) return null
    const pendingNotice = pendingStaleCanvasNotice.get(sessionManager)
    if (pendingNotice && pendingNotice.tenantId === tenant && pendingNotice.sessionVersion === sessionVersion) {
      return pendingNotice.canvasId
    }
    return null
  })

  const syncRouteCanvasId = useCallback(
    (id?: string) => {
      if (id && tenant) {
        pendingStaleCanvasNotice.delete(sessionManager)
        setStaleRejectedCanvasId(null)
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

  const [store] = useState(createWorkspace)
  const activeProjectId = useStore(store, (s) => s.saved?.project_id ?? initialProjectId ?? undefined)
  const datasetParams = useMemo(
    () => (activeProjectId ? { project_id: activeProjectId } : undefined),
    [activeProjectId],
  )

  const query = useListAnalysisDatasets(datasetParams, {
    query: {
      queryKey: withTenantQueryKey(getListAnalysisDatasetsQueryKey(datasetParams), tenant),
      enabled: !!tenant && canReadDatasets,
    },
  })
  const datasets = useMemo(
    () => (canReadDatasets && query.data?.status === 200 ? query.data.data.items : EMPTY_DATASETS),
    [canReadDatasets, query.data],
  )

  const projectsQuery = useListAnalysisProjects({
    query: {
      queryKey: withTenantQueryKey(getListAnalysisProjectsQueryKey(), tenant),
      enabled: Boolean(tenant && canRead && manage),
    },
  })
  const projects = useMemo(
    () => (canRead && manage && projectsQuery.data?.status === 200 ? projectsQuery.data.data.items : EMPTY_PROJECTS),
    [canRead, manage, projectsQuery.data],
  )

  const types = useListAnalysisNodeTypes({
    query: {
      queryKey: withTenantQueryKey(getListAnalysisNodeTypesQueryKey(), tenant),
      enabled: !!tenant && canRead,
      select: (response) => ({
        catalog: catalogue(response.status === 200 ? response.data.items : []),
        formulaFunctions: response.status === 200 ? (response.data.formula_functions ?? []) : [],
      }),
    },
  })
  const catalog = types.data?.catalog
  const formulaFunctions = types.data?.formulaFunctions
  const specs = useMemo(() => catalog ?? {}, [catalog])
  const source = specs.dataset

  const [fitRequest, requestFit] = useState(0)
  const [densityPreference, setDensityPreference] = useState<CanvasDensityPreference>('standard')
  const [autoDensity, setAutoDensity] = useState<CanvasDensity>('standard')
  const currentZoomRef = useRef(1)
  const effectiveDensity: CanvasDensity = densityPreference === 'auto' ? autoDensity : densityPreference
  const handleDensityChange = useCallback((next: CanvasDensityPreference) => {
    setDensityPreference(next)
    if (next === 'auto') {
      setAutoDensity((prev) => resolveAutoDensityByZoom(currentZoomRef.current, prev))
    }
  }, [])
  const handleZoomChange = useCallback((zoom: number) => {
    currentZoomRef.current = zoom
    setAutoDensity((prev) => resolveAutoDensityByZoom(zoom, prev))
  }, [])
  const [canvasFullscreen, setCanvasFullscreen] = useState(false)
  const [containerWidth, setContainerWidth] = useState(0)
  const canvasRootRef = useRef<HTMLDivElement | null>(null)
  const [panelWidths, setPanelWidths] = useState(loadCanvasPanelWidths)
  const updateLeftPanelWidth = useCallback((left: number) => {
    setPanelWidths((prev) => ({ ...prev, left }))
  }, [])
  const commitLeftPanelWidth = useCallback((left: number) => {
    setPanelWidths((prev) => {
      const next = { ...prev, left }
      saveCanvasPanelWidths(next)
      return next
    })
  }, [])
  const updateRightPanelWidth = useCallback((right: number) => {
    setPanelWidths((prev) => ({ ...prev, right }))
  }, [])
  const commitRightPanelWidth = useCallback((right: number) => {
    setPanelWidths((prev) => {
      const next = { ...prev, right }
      saveCanvasPanelWidths(next)
      return next
    })
  }, [])
  const [useCache, setUseCache] = useState(DEFAULT_USE_CACHE)
  const [collapsed, collapse] = useState(false)
  const [dismissedEntryNotice, setDismissedEntryNotice] = useState('')
  const [inspectorOpen, setInspectorOpen] = useState(false)
  const [inspectorTab, setInspectorTab] = useState<InspectorTab>('props')
  const [commentCountsState, setCommentCountsState] = useState<{
    canvasId?: string
    summary: NodeCommentCountsSummary
  }>({ summary: EMPTY_COMMENT_COUNTS })
  const [dockAutoExpand, setDockAutoExpand] = useState(0)
  const [dockToggleSignal, setDockToggleSignal] = useState(0)
  const [revealRequest, requestReveal] = useState<{ id: string }>()
  const [liveMessage, setLiveMessage] = useState('')
  const [toastMessage, setToastMessage] = useState('')
  const [modal, show] = useState<ModalState | null>(null)
  const [modelAccessModal, setModelAccessModal] = useState<{
    canvasId?: string
    taskId?: string
    conversationId?: string
  } | null>(null)
  const [crdtSessionState, setCrdtSessionState] = useState<{ canvasId: string; state: CrdtSessionState } | null>(null)
  const [crdtRevokedCanvas, setCrdtRevokedCanvas] = useState<{ canvasId: string; message: string } | null>(null)
  const [crdtResetNonce, setCrdtResetNonce] = useState(0)
  const crdtSessionRef = useRef<CrdtSessionHandle | null>(null)
  const sharePrivateDraftOnJoinRef = useRef(false)
  const lastAppliedRemoteKeyRef = useRef('')
  const lastPushedCrdtKeyRef = useRef('')
  const narrow = useRef<boolean | undefined>(undefined)
  const wideForInspector = useRef<boolean | undefined>(undefined)

  const announce = useCallback((text: string) => {
    setLiveMessage(text)
  }, [])

  const showToast = useCallback((text: string) => {
    setToastMessage(text)
  }, [])

  useEffect(() => {
    if (!toastMessage) return
    const timer = window.setTimeout(() => {
      setToastMessage('')
    }, 3000)
    return () => {
      window.clearTimeout(timer)
    }
  }, [toastMessage])

  useEffect(() => {
    if (!canvasFullscreen) return
    const rootEl = canvasRootRef.current
    const inertRestorers: Array<() => void> = []
    // 全屏 fixed 覆盖壳层时，将非门户祖先兄弟（顶栏/侧栏导航等）设为 inert + aria-hidden，防止 Tab 聚焦落入背景导航。
    if (rootEl) {
      let current: HTMLElement = rootEl
      while (current.parentElement && current.parentElement !== document.body) {
        const parent: HTMLElement = current.parentElement
        for (const child of Array.from(parent.children)) {
          if (child === current || !(child instanceof HTMLElement)) continue
          if (child.getAttribute('role') === 'dialog' || child.getAttribute('role') === 'alertdialog') continue
          const prevHasInertAttr = child.hasAttribute('inert')
          const prevAriaHidden = child.getAttribute('aria-hidden')
          child.inert = true
          child.setAttribute('inert', '')
          child.setAttribute('aria-hidden', 'true')
          inertRestorers.push(() => {
            child.inert = prevHasInertAttr
            if (prevHasInertAttr) child.setAttribute('inert', '')
            else child.removeAttribute('inert')
            if (prevAriaHidden === null) child.removeAttribute('aria-hidden')
            else child.setAttribute('aria-hidden', prevAriaHidden)
          })
        }
        current = parent
      }
    }

    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== 'Escape' || event.defaultPrevented) return
      if (modal || modelAccessModal) return
      if (isEditableShortcutTarget(event.target) || isEditableShortcutTarget(document.activeElement)) return
      if (
        document.querySelector(
          '[role="dialog"], [role="alertdialog"], [role="menu"], [role="listbox"], [data-slot="popover-content"], [data-slot="modal-dialog"]',
        )
      ) {
        return
      }
      setCanvasFullscreen(false)
      announce('已退出全屏专注模式')
    }
    window.addEventListener('keydown', onKeyDown)
    return () => {
      window.removeEventListener('keydown', onKeyDown)
      for (const restore of inertRestorers) restore()
    }
  }, [announce, canvasFullscreen, modal, modelAccessModal])

  const observeWidth = useCallback((container: HTMLDivElement | null) => {
    canvasRootRef.current = container
    if (!container) return
    const initialWidth = Math.round(container.getBoundingClientRect().width)
    if (initialWidth > 0) setContainerWidth(initialWidth)
    const observer = new ResizeObserver(([entry]) => {
      if (!entry?.contentRect.width) return
      const width = entry.contentRect.width
      setContainerWidth(Math.round(width))
      const next = width < 640
      if (next !== narrow.current) {
        narrow.current = next
        requestReveal(undefined)
        collapse(next)
      }
      const nextWide = width >= 1024
      if (nextWide !== wideForInspector.current) {
        wideForInspector.current = nextWide
        setInspectorOpen(nextWide)
      }
    })
    observer.observe(container)
    return () => {
      observer.disconnect()
    }
  }, [])

  const {
    revision,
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
    portRuns,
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
    privateDraftIsolated,
    conflict,
    validationError,
  } = useStore(store)

  const { plan, selected, parameters } = current
  const execution = useCanvasRun(plan, catalog)
  const excel = useExcelPreflight(store)
  const pendingRun = useRef<{ canvasId?: string; values: RunParameters } | null>(null)
  const hadNodesRef = useRef(false)

  useEffect(() => {
    const hasNodes = plan.nodes.length > 0
    if (hasNodes && !hadNodesRef.current) {
      setDockAutoExpand((n) => n + 1)
    }
    hadNodesRef.current = hasNodes
  }, [plan.nodes.length])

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
  const dataset = root?.type === 'dataset' ? datasets.find((d) => d.id === root.config.dataset_id) : undefined
  const hasReadySource = roots.some((n) =>
    n.type === 'excel' ? sourceConfigured(n) : datasets.some((d) => d.id === n.config.dataset_id),
  )
  const hasPerson = roots.some(
    (n) => n.type === 'dataset' && datasets.some((d) => d.id === n.config.dataset_id && d.person_related),
  )
  const hasDatabaseInput = plan.nodes.some(isDatabaseInput)
  const dirty = isDraftDirty(current, saved)
  const isCrdtRevokedForSaved = Boolean(saved && crdtRevokedCanvas?.canvasId === saved.id)
  const crdtCanvasId =
    saved &&
    draftReady &&
    !corruptedMessage &&
    Boolean(catalog) &&
    !session?.support &&
    canRead &&
    Boolean(tenant) &&
    !privateDraftIsolated &&
    !isCrdtRevokedForSaved
      ? saved.id
      : null
  const crdtState: CrdtSessionState = isCrdtRevokedForSaved
    ? {
        ...INITIAL_CRDT_SESSION_STATE,
        status: 'revoked',
        canEdit: false,
        revokedReason: crdtRevokedCanvas?.message ?? '您的画布访问权限已撤销，实时协同连接已断开。',
        notice: crdtRevokedCanvas?.message ?? '您的画布访问权限已撤销，实时协同连接已断开。',
      }
    : crdtCanvasId && crdtSessionState?.canvasId === crdtCanvasId
      ? crdtSessionState.state
      : INITIAL_CRDT_SESSION_STATE

  const editable =
    manage &&
    draftReady &&
    !draftUnavailable &&
    !conflict &&
    !corruptedMessage &&
    crdtState.status !== 'revoked' &&
    (!saved || saved.can_edit) &&
    (author || !saved?.definition.nodes.some((n) => n.type === 'python'))

  const catalogueVersions = useMemo(
    () =>
      canReadDatasets && query.data?.status === 200
        ? Object.fromEntries(query.data.data.items.map((d) => [d.id, d.version]))
        : undefined,
    [canReadDatasets, query.data],
  )
  const hasDatasetDependency = roots.some((n) => n.type === 'dataset' && Boolean(n.config.dataset_id))
  const versions = !hasDatasetDependency
    ? EMPTY_VERSIONS
    : roots.every(
          (n) => n.type !== 'dataset' || !n.config.dataset_id || catalogueVersions?.[n.config.dataset_id] !== undefined,
        )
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

  const clearAnalysisCaches = useCallback(() => {
    const predicate = (q: { queryKey: readonly unknown[] }) =>
      q.queryKey.some((part) => typeof part === 'string' && part.startsWith('/api/v1/tenant/analysis'))
    void queryClient.cancelQueries({ predicate })
    queryClient.removeQueries({ predicate })
  }, [queryClient])

  const handleRevokedAccess = useCallback(() => {
    if (execution.running) {
      void execution.cancel()
    }
    store.getState().clearRun()
    store.setState({ schema: {}, sqlPending: undefined })
    excel.clearAll()
    setCommentCountsState({ summary: EMPTY_COMMENT_COUNTS })
    show(null)
    clearAnalysisCaches()
    announce('访问权限已变更，已清理本地运行结果与查询缓存')
  }, [announce, clearAnalysisCaches, excel, execution, store])

  // 账号/租户切换或会话重置后立即清理运行结果、内存表格与 TanStack Query 缓存。
  const identityKey = `${tenant ?? ''}:${accountId ?? ''}:${String(sessionVersion)}`
  const prevIdentityRef = useRef(identityKey)
  useEffect(() => {
    if (prevIdentityRef.current !== identityKey) {
      prevIdentityRef.current = identityKey
      store.getState().clearRun()
      store.setState({ schema: {}, sqlPending: undefined })
      excel.clearAll()
      clearAnalysisCaches()
    }
  }, [identityKey, clearAnalysisCaches, excel, store])

  useEffect(() => {
    return sessionManager.subscribeSessionReset(() => {
      crdtSessionRef.current?.destroy()
      crdtSessionRef.current = null
      setCrdtSessionState(null)
      setCrdtRevokedCanvas(null)
      pendingStaleCanvasNotice.delete(sessionManager)
      setStaleRejectedCanvasId(null)
      store.getState().clearRun()
      store.setState({ schema: {}, sqlPending: undefined })
      excel.clearAll()
      setCommentCountsState({ summary: EMPTY_COMMENT_COUNTS })
      clearAnalysisCaches()
    })
  }, [clearAnalysisCaches, excel, store])

  // 权限被撤销时立即清理对应的本地结果与查询缓存，禁止依赖旧缓存继续展示或重跑。
  const prevPermsRef = useRef({ canRead, canReadDatasets, execute })
  useEffect(() => {
    const prev = prevPermsRef.current
    prevPermsRef.current = { canRead, canReadDatasets, execute }
    if ((prev.canRead && !canRead) || (prev.execute && !execute) || (prev.canReadDatasets && !canReadDatasets)) {
      if (execution.running) {
        void execution.cancel()
      }
      store.getState().clearRun()
      store.setState({ schema: {}, sqlPending: undefined })
      if (!canRead || !execute) excel.clearAll()
      if (!canRead) {
        store.getState().open(undefined, false)
        clearAnalysisCaches()
      } else {
        if (!canReadDatasets) {
          queryClient.removeQueries({
            predicate: (q) => q.queryKey[0] === '/api/v1/tenant/analysis/datasets',
          })
        }
        if (!execute) {
          queryClient.removeQueries({
            predicate: (q) => q.queryKey.some((part) => typeof part === 'string' && part.includes('/runs')),
          })
        }
      }
    }
  }, [canRead, canReadDatasets, execute, clearAnalysisCaches, excel, execution, queryClient, store, tenant])

  // 监听文件数据集输入批次（input_version）更新，及时清理旧结果以便按新批次重跑。
  const dependencyInputVersionsKey = useMemo(() => {
    if (!canReadDatasets || query.data?.status !== 200) return ''
    const pairs: Array<[string, number]> = []
    for (const rootNode of roots) {
      if (rootNode.type !== 'dataset' || !rootNode.config.dataset_id) continue
      const ds = datasets.find((d) => d.id === rootNode.config.dataset_id)
      if (ds?.input_version != null) pairs.push([ds.id, ds.input_version])
    }
    pairs.sort(([a], [b]) => a.localeCompare(b))
    return pairs.length > 0 ? `${saved?.id ?? ''}:${JSON.stringify(pairs)}` : ''
  }, [canReadDatasets, query.data, roots, datasets, saved?.id])
  const prevInputVersionsRef = useRef(dependencyInputVersionsKey)
  useEffect(() => {
    const prev = prevInputVersionsRef.current
    prevInputVersionsRef.current = dependencyInputVersionsKey
    if (!prev || !dependencyInputVersionsKey || prev === dependencyInputVersionsKey) return
    const prevCanvas = prev.split(':')[0]
    const nextCanvas = dependencyInputVersionsKey.split(':')[0]
    if (prevCanvas !== nextCanvas) return
    store.getState().clearRun()
    announce('上游文件数据集已追加新数据批次，已清理旧结果，可重新运行计算最新结果。')
  }, [dependencyInputVersionsKey, announce, store])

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

  const handleStaleCanvasRejected = useCallback(
    (rejectedId: string) => {
      if (tenant) {
        pendingStaleCanvasNotice.set(sessionManager, { tenantId: tenant, sessionVersion, canvasId: rejectedId })
      }
      setStaleRejectedCanvasId(rejectedId)
    },
    [tenant, sessionVersion],
  )

  const drafts = useDraftSession(
    store,
    !!tenant && canRead && Boolean(catalog),
    editable,
    versions,
    dirty,
    execute,
    syncRouteCanvasId,
    effectiveCanvasId,
    {
      specs: catalog,
      onVersionsChanged: handleVersionsChanged,
      onStaleCanvasRejected: handleStaleCanvasRejected,
      projectId: activeProjectId,
    },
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

  // BL-032C：仅在打开已保存画布时动态懒加载 Yjs/y-protocols 协同引擎；切换画布、切租户或卸载时立即销毁，杜绝跨画布状态泄漏。
  const crdtCallbacksRef = useRef({
    announce,
    showToast,
    handleRevokedAccess,
    queryClient,
    manage,
    author,
  })
  useLayoutEffect(() => {
    crdtCallbacksRef.current = {
      announce,
      showToast,
      handleRevokedAccess,
      queryClient,
      manage,
      author,
    }
  })

  useEffect(() => {
    if (!crdtCanvasId) {
      crdtSessionRef.current?.destroy()
      crdtSessionRef.current = null
      lastAppliedRemoteKeyRef.current = ''
      lastPushedCrdtKeyRef.current = ''
      return
    }

    let cancelled = false
    let activeHandle: CrdtSessionHandle | null = null

    void import('./crdt-collab').then(({ createCanvasCrdtSession }) => {
      if (cancelled) return
      const snap = store.getState()
      if (!snap.saved || snap.saved.id !== crdtCanvasId) return

      const sharePrivateDraft = sharePrivateDraftOnJoinRef.current
      sharePrivateDraftOnJoinRef.current = false
      const formalDraft = {
        plan: snap.saved.definition,
        parameters: snap.saved.parameters ?? [],
        canvasName: snap.saved.name,
      }
      // 仅当用户主动点击「共享此草稿并加入协同」时，才把已恢复的个人草稿作为 initialLocalDraft 同步；
      // 常规无个人草稿打开时严格以正式基线起步，绝不意外把私有草稿推送给协作者。
      const initialLocalDraft = sharePrivateDraft
        ? {
            plan: snap.current.plan,
            parameters: snap.current.parameters,
            canvasName: snap.saved.name,
          }
        : formalDraft

      const initialKey = JSON.stringify([snap.current.plan, snap.current.parameters, snap.saved.name], canonical)
      lastAppliedRemoteKeyRef.current = ''
      lastPushedCrdtKeyRef.current = initialKey

      const initialCanEdit =
        crdtCallbacksRef.current.manage &&
        snap.saved.can_edit &&
        (crdtCallbacksRef.current.author || !snap.saved.definition.nodes.some((n) => n.type === 'python'))

      const handle = createCanvasCrdtSession({
        canvasId: crdtCanvasId,
        formalDraft,
        initialLocalDraft,
        canvasName: snap.saved.name,
        initialCanEdit,
        onStateChange: (nextState) => {
          if (!cancelled) {
            setCrdtSessionState({ canvasId: crdtCanvasId, state: nextState })
          }
        },
        onRemoteDraft: (remoteDraft) => {
          if (cancelled) return
          const latest = store.getState()
          if (!latest.saved || latest.saved.id !== crdtCanvasId) return
          const currentKey = JSON.stringify(
            [latest.current.plan, latest.current.parameters, latest.saved.name],
            canonical,
          )
          const remoteKey = JSON.stringify(
            [remoteDraft.plan, remoteDraft.parameters, remoteDraft.canvasName ?? latest.saved.name],
            canonical,
          )
          if (currentKey === remoteKey) return
          lastAppliedRemoteKeyRef.current = remoteKey
          lastPushedCrdtKeyRef.current = remoteKey
          latest.applyRemoteDraft({
            plan: remoteDraft.plan,
            parameters: remoteDraft.parameters,
          })
        },
        onBaselineSynced: (newVersion, autoMergedOfflineEdits) => {
          if (cancelled) return
          void getAnalysisCanvas(crdtCanvasId)
            .then((resp) => {
              if (cancelled || resp.status !== 200) return
              store.setState((s) => (s.saved?.id === crdtCanvasId ? { saved: resp.data } : s))
              void crdtCallbacksRef.current.queryClient.invalidateQueries({
                predicate: (q) => q.queryKey[0] === '/api/v1/tenant/analysis/canvases',
              })
              const msg = autoMergedOfflineEdits
                ? `画布已更新至正式版本 v${formatNumber(newVersion)}，您的离线修改已无冲突合并`
                : `画布已同步至最新正式版本 v${formatNumber(newVersion)}`
              crdtCallbacksRef.current.showToast(msg)
              crdtCallbacksRef.current.announce(msg)
            })
            .catch(() => {
              // 若刷新正式画布元信息瞬时失败，保留当前画布内容待下次校准
            })
        },
        onBaselineConflict: (serverVersion) => {
          if (cancelled) return
          const msg = `画布已发布正式版本 v${formatNumber(serverVersion)}，与本地未保存修改存在冲突，请点击「合并冲突」逐项裁决`
          crdtCallbacksRef.current.showToast(msg)
          crdtCallbacksRef.current.announce(msg)
        },
        onCapabilityChanged: (nextCanEdit) => {
          if (cancelled) return
          store.setState((s) => (s.saved?.id === crdtCanvasId ? { saved: { ...s.saved, can_edit: nextCanEdit } } : s))
          const msg = nextCanEdit ? '已恢复该画布的实时协同编辑权限' : '您的画布编辑权限已降级为只读视图'
          crdtCallbacksRef.current.showToast(msg)
          crdtCallbacksRef.current.announce(msg)
        },
        onAccessRevoked: (_reason, message) => {
          if (cancelled) return
          // 锁定当前画布的已撤权状态，防止 clearAnalysisCaches 引发 catalog 瞬时重建后循环重连
          setCrdtRevokedCanvas({ canvasId: crdtCanvasId, message })
          crdtCallbacksRef.current.handleRevokedAccess()
          crdtCallbacksRef.current.showToast(message)
          crdtCallbacksRef.current.announce(message)
        },
      })

      activeHandle = handle
      crdtSessionRef.current = handle
      handle.updateAwareness({ selectedNodeId: snap.current.selected || null })
    })

    return () => {
      cancelled = true
      activeHandle?.destroy()
      if (crdtSessionRef.current === activeHandle) {
        crdtSessionRef.current = null
      }
      lastAppliedRemoteKeyRef.current = ''
      lastPushedCrdtKeyRef.current = ''
    }
  }, [crdtCanvasId, identityKey, crdtResetNonce, store])

  useEffect(() => {
    if (!crdtCanvasId || !saved || saved.id !== crdtCanvasId) return
    const draftKey = JSON.stringify([plan, parameters, saved.name], canonical)
    if (draftKey === lastAppliedRemoteKeyRef.current) {
      lastAppliedRemoteKeyRef.current = ''
      return
    }
    if (draftKey === lastPushedCrdtKeyRef.current) return
    if (!editable || !crdtState.canEdit || crdtState.status === 'revoked') return
    const sessionHandle = crdtSessionRef.current
    if (!sessionHandle) return
    lastPushedCrdtKeyRef.current = draftKey
    sessionHandle.pushLocalDraft({
      plan,
      parameters,
      canvasName: saved.name,
    })
  }, [crdtCanvasId, saved, plan, parameters, editable, crdtState.canEdit, crdtState.status])

  useEffect(() => {
    if (!crdtCanvasId) return
    crdtSessionRef.current?.updateAwareness({ selectedNodeId: selected || null })
  }, [crdtCanvasId, selected])

  const handleCanvasCursorMove = useCallback((point: CrdtCursorPoint | null) => {
    crdtSessionRef.current?.updateAwareness({ cursor: point })
  }, [])

  const handleDraggingNodeChange = useCallback((nodeId: string | null) => {
    crdtSessionRef.current?.updateAwareness({ draggingNodeId: nodeId })
  }, [])

  const handleCrdtReconnect = useCallback(() => {
    crdtSessionRef.current?.reconnect()
  }, [])

  const handleJoinCollabWithPrivateDraft = useCallback(() => {
    sharePrivateDraftOnJoinRef.current = true
    store.setState({ privateDraftIsolated: false })
    showToast('已确认共享当前草稿并加入实时协同')
    announce('已确认共享当前草稿并加入实时协同')
  }, [announce, showToast, store])

  const pending = planSafe ? plan.nodes.filter((n) => needsConfirmation(n, saved)) : []
  const isCodeChanged = (n: Step) =>
    (n.type === 'sql' || n.type === 'python') &&
    (!saved?.definition.nodes.some((old) => old.id === n.id) ||
      codeLineage(plan, parameters, n.id) !== codeLineage(saved.definition, saved.parameters ?? [], n.id))
  const anyChangedCode = dirty && planSafe && plan.nodes.some(isCodeChanged)
  // 预览锁定仅覆盖当前选中节点及其上游祖先链，避免下游代码改动误锁上游普通节点预览。
  const changedCode =
    dirty && planSafe && (selected ? safeAncestors(plan, selected).some(isCodeChanged) : anyChangedCode)

  const runsParams = useMemo(() => ({ limit: 10 }), [])
  const runsQuery = useListAnalysisCanvasRuns(saved?.id ?? '', runsParams, {
    query: {
      queryKey: withTenantQueryKey(getListAnalysisCanvasRunsQueryKey(saved?.id ?? '', runsParams), tenant),
      enabled: !!tenant && canRead && Boolean(saved?.id),
    },
  })
  const recentRuns = runsQuery.data?.status === 200 ? runsQuery.data.data.items : undefined
  const refetchRuns = runsQuery.refetch

  const outputs = node && catalog ? specs[node.type]?.outputs : undefined
  const port = outputs?.find((p) => p.name === current.port)?.name ?? outputs?.[0]?.name
  const key = port ? address(selected, port) : ''
  const [autonomousLive, setAutonomousLive] = useState<AutonomousLivePreviewState | null>(null)
  const [autonomousPreviewDismissedForTask, setAutonomousPreviewDismissedForTask] = useState<string | null>(null)
  const [aiWorkMode, setAiWorkMode] = useState<'manual' | 'collaborative'>('collaborative')
  const autonomousWorkbenchOpen = modal?.type === 'autonomous_explore' && Boolean(saved)
  const autonomousPreviewDismissed = Boolean(
    autonomousLive && autonomousPreviewDismissedForTask === autonomousLive.task.id,
  )

  const autonomousWorkingPlan = useMemo(() => {
    if (!autonomousWorkbenchOpen || !autonomousLive || !saved) return null
    // 画布强归属校验：仅渲染属于当前正式画布的工作副本，防止切画布瞬间残留旧任务预览
    if (autonomousLive.task.canvas_id !== saved.id) return null
    return extractWorkingPlan(autonomousLive.task)
  }, [autonomousWorkbenchOpen, autonomousLive, saved])
  const autonomousPreviewDiff = useMemo(() => {
    if (!saved || !autonomousWorkingPlan) return null
    return difference(saved.definition, autonomousWorkingPlan)
  }, [saved, autonomousWorkingPlan])
  const autonomousPreviewProgress = useMemo(
    () =>
      autonomousLive
        ? buildAutonomousNodeProgress(autonomousLive.task, {
            streaming: autonomousLive.streaming,
            activeStepNo: autonomousLive.activeStepNo,
          })
        : [],
    [autonomousLive],
  )
  const autonomousAddedNodeCount = useMemo(() => {
    if (!autonomousPreviewDiff) return 0
    let count = 0
    for (const change of autonomousPreviewDiff.nodes.values()) {
      if (change === '新增') count += 1
    }
    return count
  }, [autonomousPreviewDiff])
  const showAutonomousCanvasPreview = Boolean(
    !comparison && autonomousWorkbenchOpen && autonomousLive && autonomousPreviewDiff && !autonomousPreviewDismissed,
  )
  const autonomousPreviewFitRequest = useMemo(() => {
    if (!showAutonomousCanvasPreview || !autonomousWorkingPlan) return fitRequest
    // 每当工作副本节点拓扑随流式步进或撤销变化时，自动适应视口以完整展示 AI 新增/回退后的节点全貌
    const sig = autonomousWorkingPlan.nodes.map((n) => n.id).join(',')
    return fitRequest + sig.length + autonomousWorkingPlan.nodes.length * 17 + (autonomousLive?.task.version ?? 0) * 3
  }, [showAutonomousCanvasPreview, autonomousWorkingPlan, autonomousLive?.task.version, fitRequest])

  const diff = comparison && difference(plan, comparison.draft.plan)
  const ready = planSafe && plan.nodes.every((n) => Boolean(specs[n.type]))
  const hasResolvedSource = Boolean(
    connectedRoot &&
    (connectedRoot.type === 'excel'
      ? Object.keys((connectedRoot.config as { columns?: Record<string, unknown> }).columns ?? {}).length > 0
      : dataset),
  )
  const info = hasResolvedSource && ready ? structure(plan, selected, datasets, known, specs, port) : undefined
  const problems = useMemo(() => (ready ? draftIssues(plan, specs, issues) : issues), [ready, issues, plan, specs])
  const selectedProblem = problems.find((i) => i.node_id === selected)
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
            dataset,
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
      dataset,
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

  const savedNodeIds = useMemo(() => new Set(saved?.definition.nodes.map((n) => n.id) ?? []), [saved])
  const currentNodeIds = useMemo(() => new Set(plan.nodes.map((n) => n.id)), [plan.nodes])
  const currentFormalPlanDigest = useMemo(() => {
    if (dirty || lastRun?.state !== 'succeeded' || lastRun.candidate) return null
    for (const res of Object.values(results)) {
      const digest = (res as { node_evidence?: { plan_digest?: string | null } } | undefined)?.node_evidence
        ?.plan_digest
      if (typeof digest === 'string' && digest.length > 0) return digest
    }
    return null
  }, [dirty, lastRun, results])
  const openModelAccessRecords = useCallback(
    (opts?: { taskId?: string; conversationId?: string }) => {
      setModelAccessModal({
        canvasId: saved?.id,
        taskId: opts?.taskId,
        conversationId: opts?.conversationId,
      })
    },
    [saved?.id],
  )
  const headerNodeNames = useMemo(
    () => new Map(plan.nodes.map((n) => [n.id, nodeDisplayName(plan, n.id, specs)])),
    [plan, specs],
  )

  const commentCounts =
    saved?.id && canRead && commentCountsState.canvasId === saved.id ? commentCountsState.summary : EMPTY_COMMENT_COUNTS

  const handleCommentCountsChange = useCallback(
    (summary: NodeCommentCountsSummary) => {
      setCommentCountsState({ canvasId: saved?.id, summary })
    },
    [saved?.id],
  )

  const openCommentsTab = useCallback(() => {
    setInspectorTab('comments')
    setInspectorOpen(true)
  }, [])

  const toggleAiTab = useCallback(() => {
    if (inspectorOpen && inspectorTab === 'ai') {
      setInspectorOpen(false)
    } else {
      setInspectorTab('ai')
      setInspectorOpen(true)
    }
  }, [inspectorOpen, inspectorTab])

  const aiControls = useMemo(
    () => ({
      open: inspectorOpen && inspectorTab === 'ai',
      toggle: toggleAiTab,
    }),
    [inspectorOpen, inspectorTab, toggleAiTab],
  )

  const lineageContext = useMemo(
    () => ({
      currentPlanDigest: currentFormalPlanDigest,
      savedCanvasVersion: saved?.version ?? null,
      isDraftDirty: dirty,
      canvasNodeIds: currentNodeIds,
      onOpenModelAccessRecords: openModelAccessRecords,
    }),
    [currentFormalPlanDigest, saved?.version, dirty, currentNodeIds, openModelAccessRecords],
  )

  useAnalysisBinding(
    tenant,
    saved?.id,
    bindingEvidence,
    bindingEditor,
    bindingContext,
    locateNode,
    aiControls,
    lineageContext,
  )

  const error = formatAnalysisActionError(action.error, planSafe ? plan : undefined, catalog)
  const conflictKind = action.error instanceof ApiError ? action.error.detail?.conflict_kind : undefined
  const isRunVersionConflict =
    action.error instanceof ApiError &&
    action.error.code === 'OBJECT_VERSION_CONFLICT' &&
    (conflictKind === 'input_version_mismatch' || conflictKind === 'dataset_version_mismatch')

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
    setDockAutoExpand((n) => n + 1)
    // 运行值仅属于本次提交。预检期间换画布或重新提交后，旧文件不能用于执行。
    const submission = { canvasId: item?.id, values }
    const signature = JSON.stringify([snapshot.current.plan, snapshot.current.parameters, values])
    pendingRun.current = submission
    let prepared
    try {
      prepared = await excel.prepare(snapshot.current.plan, target, datasets, catalog, {
        reuseCached: Boolean(target),
      })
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
          snapshot.beginRun(run_id, ports, !!candidate, {
            canvasId: item?.id,
            canvasVersion: item?.version,
            parameters: values,
          })
          if (candidate && target && output)
            return stream.preview({
              ...contentOf(snapshot.current, candidate, item, activeProjectId),
              excel_inputs: prepared.excel_inputs,
              run_id,
              node_id: target,
              port: output,
              values,
            })
          if (!item) throw new Error('请先保存画布')
          const expectedVersions = resolveExpectedRunVersions(snapshot.current.plan, datasets)
          return stream.execute(
            item.id,
            buildExecuteCanvasBody(
              {
                excel_inputs: prepared.excel_inputs,
                run_id,
                version: item.version,
                node_id: target,
                port: output,
                parameters: values,
                ...expectedVersions,
              },
              useCache,
            ),
          )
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
      if (!candidate && item) void refetchRuns()
    } catch (err) {
      const status = GetAnalysisRun200Response.safeParse(err instanceof ApiError && err.detail?.status)
      if (err instanceof ApiError && (err.status === 403 || err.status === 404)) {
        handleRevokedAccess()
      } else if (err instanceof ApiError && (err.status === 409 || err.code === 'OBJECT_VERSION_CONFLICT')) {
        // 上游版本或文件批次冲突时立即清空旧运行结果，并刷新数据集目录等待按新版本重跑。
        store.getState().clearRun()
        void queryClient.invalidateQueries({
          predicate: (q) =>
            q.queryKey[0] === '/api/v1/tenant/analysis/datasets' ||
            q.queryKey[0] === '/api/v1/tenant/analysis/canvases',
        })
      } else if (id) {
        snapshot.stopRun(id, 'failed', status.success && status.data.run_id === id ? status.data.nodes : [])
      }
      announce('分析运行失败')
      if (!candidate && item && !(err instanceof ApiError && (err.status === 403 || err.status === 404))) {
        void refetchRuns()
      }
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
    setCrdtRevokedCanvas(null)
    if (effectiveCanvasId !== id) syncRouteCanvasId(id)
    if (!keep) requestFit((n) => n + 1)
    setToastMessage('')
    show(null)
    if (execute && start) {
      if (item.parameters?.length) show({ type: 'run' })
      else await run({})
    }
  }

  const handleDiscardPrivateDraftAndJoin = () => {
    const activeSaved = store.getState().saved
    if (!activeSaved) return
    action.mutate(async () => {
      sharePrivateDraftOnJoinRef.current = false
      await load(activeSaved.id, false, false, { abandon: true, readDraft: false })
      setCrdtResetNonce((n) => n + 1)
      showToast('已丢弃个人草稿并进入共享实时协同')
      announce('已丢弃个人草稿并进入共享实时协同')
    })
  }

  const replace = (item?: CanvasItem, start = false, abandon = false) => {
    action.mutate(async () => {
      if (!abandon && draftReady && !draftError && !corruptedMessage) await drafts.flush()
      if (item) {
        excel.clearAll()
        await load(item.id, false, start, { abandon })
        return
      }
      excel.clearAll()
      if (abandon)
        await drafts.abandonAndOpen(undefined, false, true, undefined, { specs: catalog, projectId: activeProjectId })
      else await drafts.open(undefined, false, true, undefined, { specs: catalog, projectId: activeProjectId })
      setToastMessage('')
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
    setDockAutoExpand((n) => n + 1)
    if (target && !keepSelection) select(target, output)
    if (parameters.length) show({ type: 'run', target, port: output })
    else action.mutate(() => run({}, target, output))
  }

  const configure = (step: Step) => {
    if (!busy && planSafe) show({ type: 'edit', node: step })
  }

  const requestDeleteNode = (nodeId: string, forceBranchDialog = false) => {
    if (!editable || busy || !planSafe) return
    const targetNode = plan.nodes.find((n) => n.id === nodeId)
    if (!targetNode) return
    const affected = affectedByRemoveBranch(plan, nodeId)
    const downstream = affected.filter((n) => n.id !== nodeId)
    if (downstream.length === 0 && !forceBranchDialog) {
      const removedName = nodeDisplayName(plan, nodeId, specs)
      const next = removeBranch({ ...current, selected: nodeId })
      edit(next)
      if (next.selected) requestReveal({ id: next.selected })
      const message = `已删除「${removedName}」，可按 ${formatShortcut('⌘Z')} 撤销`
      showToast(message)
      announce(message)
      return
    }
    if (nodeId !== selected) select(nodeId)
    show({ type: 'remove', nodeId })
  }

  const add = (spec: Spec, point?: Position, item?: DatasetItem) => {
    if (!editable || busy || plan.nodes.length >= 64 || !spec.can_add) return
    if (spec.type === 'subflow' && !point) {
      show({ type: 'subflow' })
      return
    }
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
      const rejectReason =
        !point && node && info && port && spec.inputs.length > 0 && plan.edges.length < 128
          ? incompatibleInputReason(spec, info)
          : null
      notice = rejectReason
        ? `已添加「${addedLabel}」（未自动连线：${rejectReason}）`
        : `已添加「${addedLabel}」（未自动连线，请手动连接上游端口）`
    }
    showToast(notice)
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
    !hasReadySource ||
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
                      : anyChangedCode
                        ? '代码或上游已变更，请先保存并确认'
                        : !versions || !hasReadySource
                          ? '请先选择数据集或挂载本地表格文件'
                          : validationError
                            ? '列结构校验未通过，请先检查节点配置'
                            : busy
                              ? '正在处理当前操作，请稍候'
                              : undefined

  const visibleResults = useMemo(
    () => (execute && versions && !conflict && !corruptedMessage ? results : {}),
    [execute, versions, conflict, corruptedMessage, results],
  )
  const branchCompareOptions = useMemo<BranchCompareOption[]>(() => {
    if (!planSafe) return []
    const items: BranchCompareOption[] = []
    for (const [portKey, portResult] of Object.entries(visibleResults)) {
      if (!portResult) continue
      const runSnapshot = portRuns[portKey]
      if (!runSnapshot) continue
      const matched = plan.nodes.find((n) => n.id === portResult.node_id)
      if (!matched) continue
      const spec = specs[matched.type]
      const portMeta = spec?.outputs.find((p) => p.name === portResult.port)
      const nodeName = nodeDisplayName(plan, matched.id, specs)
      const label = spec && spec.outputs.length > 1 ? `${nodeName} · ${portMeta?.label ?? portResult.port}` : nodeName
      items.push({
        key: portKey,
        nodeId: portResult.node_id,
        port: portResult.port,
        label,
        result: portResult,
        runSnapshot,
      })
    }
    return items
  }, [planSafe, visibleResults, portRuns, plan, specs])

  const resolveOfficialPortRun = (nodeId: string, portName: string): PortRunSnapshot | undefined => {
    if (!saved || dirty) return undefined
    const snap = portRuns[address(nodeId, portName)]
    if (!snap || snap.candidate) return undefined
    if (snap.canvasId !== saved.id || snap.canvasVersion !== saved.version) return undefined
    return snap
  }

  const handleInsertSubflow = (item: SubflowItem, replaceNodeId?: string, insertOptions?: SubflowInsertOptions) => {
    if (!editable || busy) return
    const subflowSpec = specs.subflow
    const config = buildSubflowConfigFromItem(item, insertOptions)
    if (replaceNodeId) {
      const targetNode = plan.nodes.find((n) => n.id === replaceNodeId && n.type === 'subflow')
      if (targetNode) {
        const updatedNode = { ...targetNode, label: item.name, config } as Step
        edit(updateNode(current, updatedNode))
        showToast(`已切换子流程为「${item.name}」（v${formatNumber(item.version)}）`)
        announce(`已切换子流程为「${item.name}」`)
        return
      }
    }
    if (!subflowSpec || !subflowSpec.can_add || plan.nodes.length >= 64) return
    const attach =
      !!node &&
      !!info &&
      !!port &&
      subflowSpec.inputs.length > 0 &&
      plan.edges.length < 128 &&
      allowed(subflowSpec, info)
    const placed = placeNode({ ...current, port: attach ? port : undefined }, subflowSpec)
    const createdNode = placed.plan.nodes.find((n) => n.id === placed.selected)
    if (!createdNode) return
    const configured = updateNode(placed, { ...createdNode, label: item.name, config } as Step)
    edit(configured)
    requestFit((n) => n + 1)
    const notice = `已插入子流程「${item.name}」（v${formatNumber(item.version)}）`
    showToast(notice)
    announce(notice)
  }

  const handleCloneComparisonBranch = (targetNodeId: string) => {
    if (!editable || busy || !planSafe) return
    const res = cloneBranchAsComparison(current, targetNodeId, { specs, datasets, schema: known })
    if ('error' in res) {
      showToast(res.error)
      announce(res.error)
      return
    }
    edit(res.draft)
    requestReveal({ id: res.clonedTerminalId })
    const notice = '已复制为对比分支，可调整参数后点击「分支对比」核对差异'
    showToast(notice)
    announce(notice)
  }

  const handleQuickChartChange = (nodeId: string, patch: Partial<ChartConfig>) => {
    if (!editable || busy || !planSafe) return
    const latest = store.getState().current
    const targetNode = latest.plan.nodes.find((n) => n.id === nodeId && n.type === 'chart')
    if (!targetNode || targetNode.type !== 'chart') return
    const updatedNode: Step = {
      ...targetNode,
      config: { ...targetNode.config, ...patch },
    }
    edit(updateNode(latest, updatedNode))
  }

  const handleCreateBranchFromSelection = (
    sourceNodeId: string,
    selection: ChartBranchSelection,
    sourcePortOverride?: string,
  ) => {
    const predicates = selection.predicates.filter((p) => p.field.trim() && p.values.length > 0)
    if (!editable || busy || !planSafe || predicates.length === 0) return
    const latest = store.getState().current
    const sourceNode = latest.plan.nodes.find((n) => n.id === sourceNodeId)
    if (!sourceNode) return

    // 隐私与受保护结果拦截：受保护、小样本抑制或仅结构结果绝不可绕过建分支
    const portToCheck = sourcePortOverride?.trim() || 'output'
    const existingPortResult = visibleResults[address(sourceNodeId, portToCheck)]
    const nodeInfo = structure(latest.plan, sourceNodeId, datasets, versions ? known : {}, specs)
    if (
      !canEnableChartSelection({
        suppressed: existingPortResult?.suppressed,
        protectedDisplay: Boolean(existingPortResult?.protected_display),
        schemaOnly: existingPortResult?.schema_only,
        personal: nodeInfo.personal,
      })
    ) {
      showToast('受保护或小样本抑制结果禁止通过选区创建分析分支')
      return
    }

    if (latest.plan.nodes.length + predicates.length > 64 || latest.plan.edges.length + predicates.length > 128) {
      showToast('画布节点或连线数量将超过上限，未创建选区分支（原画布保持不变）')
      return
    }

    // 若选区来自图表节点，则从其上游数据节点并行分叉，完整保留原图表分支与下游结构
    const incomingEdge =
      sourceNode.type === 'chart' ? latest.plan.edges.find((e) => e.target === sourceNode.id) : undefined
    let prevNodeId = incomingEdge ? incomingEdge.source : sourceNode.id
    let prevPort = incomingEdge ? incomingEdge.source_port : portToCheck

    const rawParentPos = latest.plan.positions?.[prevNodeId] as { x?: number; y?: number } | undefined
    const baseX = typeof rawParentPos?.x === 'number' ? rawParentPos.x : 160
    const baseY = typeof rawParentPos?.y === 'number' ? rawParentPos.y : 120

    let workingDraft = latest
    let suffix = workingDraft.plan.nodes.length + 1
    let lastBranchId = prevNodeId

    // 串联保留全部父层下钻路径 + 当前框选谓词，防止同名子级跨父级混入
    for (let idx = 0; idx < predicates.length; idx += 1) {
      const predicate = predicates[idx]
      if (!predicate) continue
      while (workingDraft.plan.nodes.some((n) => n.id === `branch_filter_${String(suffix)}`)) {
        suffix += 1
      }
      const branchId = `branch_filter_${String(suffix)}`
      suffix += 1
      const filterStep = {
        id: branchId,
        type: 'filter',
        config_version: 1,
        label: `选区分支·${predicate.field}`,
        config:
          predicate.values.length > 1
            ? { column: predicate.field, op: 'in', values: [...predicate.values] }
            : { column: predicate.field, op: 'eq', value: predicate.values[0] },
      } as Step
      workingDraft = updateNode(workingDraft, filterStep, undefined, {
        source: prevNodeId,
        sourceHandle: prevPort,
        target: branchId,
        targetHandle: 'main',
      })
      workingDraft.plan.positions = {
        ...workingDraft.plan.positions,
        [branchId]: { x: Math.round(baseX + 260 * (idx + 1)), y: Math.round(baseY + 140) },
      }
      prevNodeId = branchId
      prevPort = 'output'
      lastBranchId = branchId
    }

    edit({ ...workingDraft, selected: lastBranchId, port: 'output' })
    showToast(`已保留完整 ${formatNumber(predicates.length)} 层选区路径新建并行分析分支，原分支保持不变`)
  }

  // 一次性内存接收来自仪表盘的选区分叉请求（严禁从 URL 读取真实业务值），并严格校验租户会话、画布 ID/版本、节点端口与结果未过期
  const currentActorKey = useMemo(() => buildSessionActorKey(session), [session])
  useEffect(() => {
    return () => {
      clearPendingCanvasBranchHandoff()
    }
  }, [tenant, currentActorKey])

  const branchHandoffActionRef = useRef<(() => void) | null>(null)
  useEffect(() => {
    branchHandoffActionRef.current = () => {
      if (!ready || !editable || comparison || !saved || !tenant || !currentActorKey) return
      const availableNodeIds = new Set(plan.nodes.map((n) => n.id))
      const allowedPortsByNode = new Map<string, ReadonlySet<string>>()
      for (const n of plan.nodes) {
        const spec = specs[n.type]
        const ports = spec?.outputs.length ? spec.outputs.map((o) => o.name) : ['output']
        allowedPortsByNode.set(n.id, new Set(ports))
      }
      const result = consumePendingCanvasBranchHandoff({
        tenantId: tenant,
        actorKey: currentActorKey,
        canvasId: saved.id,
        currentCanvasVersion: saved.version,
        availableNodeIds,
        allowedPortsByNode,
        staleNodeIds: stale,
        hasUnsavedDraft: dirty,
        isNodeProtected: false,
      })
      if (!result.ok) {
        if (result.reason !== 'empty') {
          showToast('仪表盘选区分叉凭证已失效、草稿已有未保存改动或画布版本/节点已变更，已忽略此次跨页分叉请求')
        }
        return
      }
      handleCreateBranchFromSelection(
        result.handoff.sourceNodeId,
        { predicates: [...result.handoff.predicates] },
        result.handoff.sourcePort,
      )
    }
  })

  useEffect(() => {
    if (!ready || !saved || !tenant || !currentActorKey) return
    const timer = window.setTimeout(() => {
      branchHandoffActionRef.current?.()
    }, 0)
    return () => {
      window.clearTimeout(timer)
    }
  }, [currentActorKey, ready, saved, tenant])

  const diffParameters = useMemo<Record<string, Scalar> | undefined>(() => {
    const raw = portRuns[key]?.parameters ?? lastRun?.parameters
    if (!raw) return undefined
    const entries: Array<[string, Scalar]> = []
    for (const [k, v] of Object.entries(raw)) {
      if (typeof v === 'string' || typeof v === 'number' || typeof v === 'boolean') {
        entries.push([k, v])
      }
    }
    return entries.length > 0 ? Object.fromEntries(entries) : undefined
  }, [key, lastRun?.parameters, portRuns])

  const diffContextBase = useMemo(() => {
    if (!execute || !planSafe || comparison || corruptedMessage || conflict || draftError) {
      return undefined
    }
    const isCandidateMode = dirty || !saved
    return {
      canvasId: saved?.id ?? null,
      canvasVersion: saved?.version ?? null,
      candidate: isCandidateMode,
      draftPayload: isCandidateMode && versions ? contentOf(current, versions, saved, activeProjectId) : undefined,
      revisionKey: revision,
      parameters: diffParameters,
    }
  }, [
    activeProjectId,
    comparison,
    conflict,
    corruptedMessage,
    current,
    diffParameters,
    dirty,
    draftError,
    execute,
    planSafe,
    revision,
    saved,
    versions,
  ])

  const prepareExcelForNode = useCallback(
    async (targetNodeId: string) =>
      excel.prepare(store.getState().current.plan, targetNodeId, datasets, catalog, { reuseCached: true }),
    [catalog, datasets, excel, store],
  )

  const catalogLoading = !tenant || !canRead || types.isPending
  const catalogFailed = !catalogLoading && !source
  const removeTargetId = modal?.type === 'remove' ? modal.nodeId : ''
  const removeTargetNode = removeTargetId ? plan.nodes.find((n) => n.id === removeTargetId) : undefined
  const affectedNodes = removeTargetId ? affectedByRemoveBranch(plan, removeTargetId) : []
  const affectedDownstream = affectedNodes.filter((n) => n.id !== removeTargetId)

  const runAutoLayout = () => {
    if (!editable || !root || busy || !planSafe) return
    action.mutate(async () => {
      edit({ ...current, plan: await layout(plan, specs, effectiveDensity) })
      requestFit((n) => n + 1)
      announce('已完成自动布局')
    })
  }

  const commands: CanvasCommandMap = {
    undo: {
      id: 'undo',
      label: '撤销',
      shortcut: '⌘Z',
      enabled: editable && !catalogFailed && !busy && past.length > 0,
      run: () => {
        setToastMessage('')
        undo()
      },
    },
    redo: {
      id: 'redo',
      label: '重做',
      shortcut: '⇧⌘Z',
      enabled: editable && !catalogFailed && !busy && future.length > 0,
      run: () => {
        setToastMessage('')
        redo()
      },
    },
    autoLayout: {
      id: 'autoLayout',
      label: '自动布局',
      enabled: editable && !catalogFailed && Boolean(root) && !busy && planSafe,
      run: runAutoLayout,
    },
    fitView: {
      id: 'fitView',
      label: '适应画布',
      shortcut: '⇧1',
      enabled: plan.nodes.length > 0,
      run: () => {
        requestFit((n) => n + 1)
      },
    },
    save: {
      id: 'save',
      label: '保存画布',
      shortcut: '⌘S',
      enabled: editable && !catalogFailed && !saveDisabledReason,
      disabledReason: saveDisabledReason,
      run: () => {
        show({ type: 'save' })
      },
    },
    run: {
      id: 'run',
      label: '运行画布',
      shortcut: '⌘↵',
      enabled:
        execute &&
        saved?.can_run !== false &&
        !catalogFailed &&
        !execution.running &&
        !execution.cancelling &&
        !runDisabledReason,
      disabledReason: saved?.can_run === false ? '当前分享权限未开放运行该画布' : runDisabledReason,
      run: () => {
        preview()
      },
    },
    previewNode: {
      id: 'previewNode',
      label: '预览当前节点',
      shortcut: '⌘↵',
      enabled: execute && saved?.can_run !== false && !catalogFailed && !blocked && Boolean(node) && Boolean(port),
      disabledReason: saved?.can_run === false ? '当前分享权限未开放运行该画布' : hint,
      run: () => {
        if (node && port) preview(node.id, port)
      },
    },
    configureNode: {
      id: 'configureNode',
      label: editable ? '配置节点' : '查看节点',
      enabled: Boolean(node) && !busy && planSafe,
      run: () => {
        if (node) configure(node)
      },
    },
    duplicateNode: {
      id: 'duplicateNode',
      label: '复制选中节点',
      shortcut: '⌘C/V',
      enabled: editable && !busy && planSafe && Boolean(node),
      run: () => {
        if (!node) return
        const res = duplicateNodes(current, [node.id], { specs, datasets, schema: known })
        if ('error' in res) {
          showToast(res.error)
          announce(res.error)
          return
        }
        edit(res.draft)
        showToast(`已复制「${nodeDisplayName(plan, node.id, specs)}」`)
        announce(`已复制「${nodeDisplayName(plan, node.id, specs)}」`)
      },
    },
    cloneComparisonBranch: {
      id: 'cloneComparisonBranch',
      label: '复制为对比分支',
      enabled: editable && !busy && planSafe && Boolean(node),
      run: () => {
        if (node) handleCloneComparisonBranch(node.id)
      },
    },
    deleteNode: {
      id: 'deleteNode',
      label: '删除节点',
      shortcut: 'Delete',
      danger: true,
      enabled: editable && !busy && planSafe && Boolean(node),
      run: () => {
        if (node) requestDeleteNode(node.id, false)
      },
    },
    deleteBranch: {
      id: 'deleteBranch',
      label: '删除分支',
      shortcut: '⇧Delete',
      danger: true,
      enabled: editable && !busy && planSafe && Boolean(node),
      run: () => {
        if (node) requestDeleteNode(node.id, true)
      },
    },
    locateNode: {
      id: 'locateNode',
      label: '定位节点',
      enabled: Boolean(node),
      run: () => {
        if (node) locateNode(node.id)
      },
    },
    toggleLibrary: {
      id: 'toggleLibrary',
      label: collapsed ? '展开节点库' : '收起节点库',
      shortcut: '⌘B',
      enabled: editable && !catalogFailed,
      run: () => {
        requestReveal(collapsed && narrow.current ? { id: (comparison?.draft ?? current).selected } : undefined)
        collapse(!collapsed)
      },
    },
    toggleInspector: {
      id: 'toggleInspector',
      label: inspectorOpen ? '收起属性面板' : '展开属性面板',
      shortcut: '⌘I',
      enabled: !catalogFailed && !corruptedMessage,
      run: () => {
        setInspectorOpen((prev) => !prev)
      },
    },
    toggleDock: {
      id: 'toggleDock',
      label: '切换结果区',
      shortcut: '⌘J',
      enabled: !catalogFailed,
      run: () => {
        setDockToggleSignal((n) => n + 1)
      },
    },
    openCommandPalette: {
      id: 'openCommandPalette',
      label: '打开命令面板',
      shortcut: '⌘K',
      enabled: !catalogFailed,
      run: () => {
        show({ type: 'palette' })
      },
    },
    openShortcuts: {
      id: 'openShortcuts',
      label: '快捷键说明',
      shortcut: '?',
      enabled: true,
      run: () => {
        show({ type: 'shortcuts' })
      },
    },
  }

  const commandsRef = useRef(commands)
  const modalRef = useRef(modal)
  const addRef = useRef(add)
  const previewRef = useRef(preview)
  const seededDatasetRef = useRef<string | undefined>(undefined)
  const autoRanRef = useRef<string | undefined>(undefined)
  useLayoutEffect(() => {
    commandsRef.current = commands
    modalRef.current = modal
    addRef.current = add
    previewRef.current = preview
  })

  // 从数据集页「在画布中分析」进入空白新建画布时，自动植入对应的源节点（不覆盖已有未保存草稿）。
  useEffect(() => {
    if (
      !initialDatasetId ||
      effectiveCanvasId ||
      !editable ||
      busy ||
      !source?.can_add ||
      plan.nodes.length > 0 ||
      seededDatasetRef.current === initialDatasetId
    ) {
      return
    }
    const matched = datasets.find((d) => d.id === initialDatasetId)
    if (!matched) return
    seededDatasetRef.current = initialDatasetId
    addRef.current(source, undefined, matched)
  }, [initialDatasetId, effectiveCanvasId, editable, busy, source, plan.nodes.length, datasets])

  // 从工作流主页点击「运行」进入指定画布（?run=true）时，正式版本就绪后自动触发一次运行（带参数配方弹出参数对话框）。
  useEffect(() => {
    if (
      !autoRun ||
      !effectiveCanvasId ||
      saved?.id !== effectiveCanvasId ||
      !draftReady ||
      draftUnavailable ||
      !execute ||
      dirty ||
      blocked ||
      execution.running ||
      execution.cancelling ||
      autoRanRef.current === effectiveCanvasId
    ) {
      return
    }
    autoRanRef.current = effectiveCanvasId
    previewRef.current()
  }, [
    autoRun,
    effectiveCanvasId,
    saved?.id,
    draftReady,
    draftUnavailable,
    execute,
    dirty,
    blocked,
    execution.running,
    execution.cancelling,
  ])

  const handleBackToHub = onBackToHub
    ? () => {
        if (draftReady && !draftError && !corruptedMessage && drafts.hasPendingWork()) {
          action.mutate(async () => {
            await drafts.flush()
            onBackToHub()
          })
          return
        }
        onBackToHub()
      }
    : undefined

  // 画布全局快捷键：严格屏蔽输入框、代码编辑器、弹窗与中文输入法组合态。
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.isComposing || modalRef.current || isEditableShortcutTarget(event.target)) return
      const mod = event.metaKey || event.ctrlKey
      const keyLower = event.key.toLowerCase()
      const cmds = commandsRef.current

      if (mod && keyLower === 'z') {
        event.preventDefault()
        if (event.shiftKey) {
          if (cmds.redo.enabled) cmds.redo.run()
        } else if (cmds.undo.enabled) {
          cmds.undo.run()
        }
        return
      }
      if (mod && keyLower === 'y') {
        event.preventDefault()
        if (cmds.redo.enabled) cmds.redo.run()
        return
      }
      if (mod && keyLower === 's') {
        event.preventDefault()
        if (cmds.save.enabled) cmds.save.run()
        return
      }
      if (mod && event.key === 'Enter') {
        event.preventDefault()
        if (cmds.run.enabled) cmds.run.run()
        else if (cmds.previewNode.enabled) cmds.previewNode.run()
        return
      }
      if (mod && keyLower === 'b') {
        event.preventDefault()
        if (cmds.toggleLibrary.enabled) cmds.toggleLibrary.run()
        return
      }
      if (mod && keyLower === 'i') {
        event.preventDefault()
        if (cmds.toggleInspector.enabled) cmds.toggleInspector.run()
        return
      }
      if (mod && keyLower === 'k') {
        event.preventDefault()
        if (cmds.openCommandPalette.enabled) cmds.openCommandPalette.run()
        return
      }
      if (mod && keyLower === 'j') {
        event.preventDefault()
        if (cmds.toggleDock.enabled) cmds.toggleDock.run()
        return
      }
      if (!mod && event.shiftKey && (event.key === '!' || event.key === '1' || event.code === 'Digit1')) {
        event.preventDefault()
        if (cmds.fitView.enabled) cmds.fitView.run()
        return
      }
      if (!mod && event.key === '?') {
        event.preventDefault()
        cmds.openShortcuts.run()
      }
    }
    window.addEventListener('keydown', onKeyDown)
    return () => {
      window.removeEventListener('keydown', onKeyDown)
    }
  }, [])

  if (session && tenant && !canRead) {
    return (
      <section role="alert" className="flex min-h-[320px] flex-col items-center justify-center gap-2 p-6 text-center">
        <p className="text-base font-semibold text-foreground">暂无画布访问权限</p>
        <p className="max-w-md text-xs text-muted">
          当前账号缺少分析画布读取权限，已清理本地运行结果与查询缓存。请联系管理员核对授权。
        </p>
      </section>
    )
  }

  if (catalogLoading) {
    return (
      <p role="status" className="p-4 text-sm text-muted">
        正在加载节点库…
      </p>
    )
  }

  // 只读协作者自动隐藏左侧不可操作的节点库，释放更多画布视野；具备编辑权限但在恢复异常草稿期间保留禁用态侧栏。
  const hasEditRole =
    manage && (!saved || saved.can_edit) && (author || !saved?.definition.nodes.some((n) => n.type === 'python'))
  const showLibraryPanel = hasEditRole || !draftReady
  const libraryVisible = showLibraryPanel && !collapsed

  const datasetSlot = (
    <div className="grid shrink-0 gap-1.5 border-b border-separator/70 pb-2">
      {(editable || !root) && source && (
        <ProSelect
          aria-label={source.label}
          searchable
          placeholder={root ? '添加数据集…' : '选择数据集开始…'}
          disabled={!editable || !source.can_add || busy || plan.nodes.length >= 64}
          value=""
          options={datasets.filter((d) => !d.person_related || !hasPerson).map((d) => ({ label: d.name, value: d.id }))}
          onChange={(id) => {
            const d = datasets.find((v) => v.id === id)
            if (d) add(source, undefined, d)
          }}
        />
      )}
      {editable && ((execute && Boolean(specs.excel)) || can('analysis:dataset:manage')) && (
        <Button
          size="sm"
          variant="outline"
          className="h-7 w-full justify-start gap-1.5 px-2 text-xs"
          isDisabled={busy || plan.nodes.length >= 64}
          onPress={() => {
            show({ type: 'manual_table' })
          }}
        >
          <Table2 size={13} aria-hidden />
          手工建表 / 粘贴数据
        </Button>
      )}
      {roots.length > 0 && (
        <div className="grid gap-0.5">
          {roots.map((entry) => {
            const item = entry.type === 'dataset' ? datasets.find((d) => d.id === entry.config.dataset_id) : undefined
            const excelCached = entry.type === 'excel' ? excel.cachedFiles[entry.id] : undefined
            const excelCols = entry.type === 'excel' ? Object.keys(excelColumnsOf(entry) ?? {}).length : 0
            const entryLabel = isDatabaseInput(entry)
              ? '数据库外表 · 待选表'
              : entry.type === 'excel'
                ? excelCached
                  ? `Excel · ${excelCached.file.name}`
                  : excelCols > 0
                    ? `本地表格 · ${formatNumber(excelCols)} 列`
                    : `${nodeDisplayName(plan, entry.id, specs)}（待选文件）`
                : item?.name
                  ? item.name
                  : unconfigured(entry)
                    ? `${nodeDisplayName(plan, entry.id, specs)}（待选）`
                    : '数据集不可用'
            return (
              <Button
                key={entry.id}
                size="sm"
                variant={entry.id === selected ? 'secondary' : 'ghost'}
                aria-pressed={entry.id === selected}
                className="grid h-7 w-full min-w-0 grid-cols-[1rem_minmax(0,1fr)_0.875rem] items-center gap-1.5 px-1.5 text-start"
                onPress={() => {
                  locateNode(entry.id)
                }}
              >
                <SourceEntryIcon entry={entry} />
                <span className="min-w-0 truncate text-xs" title={entryLabel}>
                  {entryLabel}
                </span>
                <Crosshair size={12} className="shrink-0 text-muted" aria-hidden />
              </Button>
            )
          })}
        </div>
      )}
      {canReadDatasets && query.isError ? (
        <p role="alert" className="text-xs text-danger">
          数据集加载失败
        </p>
      ) : (
        !datasets.length && !query.isLoading && <p className="text-xs text-muted">暂无可用数据集，请联系管理员授权。</p>
      )}
    </div>
  )

  const entryNotice = (() => {
    if (!draftReady || corruptedMessage || conflict || draftError || busy) return undefined
    if (!effectiveCanvasId && staleRejectedCanvasId) {
      const noticeKey = `stale-canvas:${staleRejectedCanvasId}`
      if (dismissedEntryNotice !== noticeKey) {
        return {
          message: '原链接指向的画布不存在、已删除或访问权限已变更，已为您切换至空白画布。',
          actionLabel: handleBackToHub ? '返回画布中心' : undefined,
          onAction: handleBackToHub
            ? () => {
                pendingStaleCanvasNotice.delete(sessionManager)
                setStaleRejectedCanvasId(null)
                handleBackToHub()
              }
            : undefined,
          onDismiss: () => {
            pendingStaleCanvasNotice.delete(sessionManager)
            setDismissedEntryNotice(noticeKey)
            setStaleRejectedCanvasId(null)
          },
        }
      }
    }
    if (!effectiveCanvasId && initialDatasetId && !(canReadDatasets && query.isPending)) {
      const noticeKey = `seed:${initialDatasetId}`
      const matched = datasets.find((d) => d.id === initialDatasetId)
      if (plan.nodes.length === 0) {
        if (dismissedEntryNotice !== noticeKey && (!canReadDatasets || !matched || draftUnavailable)) {
          return {
            message: draftUnavailable
              ? '检测到已失效的新建画布草稿，请先丢弃草稿后再载入所选数据集。'
              : !canReadDatasets
                ? '当前账号缺少数据集读取权限，未能自动载入所选数据集。'
                : '所选数据集不存在或当前账号暂无读取权限，未能自动载入画布。',
            onDismiss: () => {
              setDismissedEntryNotice(noticeKey)
            },
          }
        }
      } else {
        const alreadyIncluded = plan.nodes.some((n) => n.type === 'dataset' && n.config.dataset_id === initialDatasetId)
        if (!alreadyIncluded && dismissedEntryNotice !== noticeKey) {
          const personBlocked = Boolean(matched && matched.person_related && hasPerson)
          const canAddMatched = Boolean(
            matched && editable && source?.can_add && plan.nodes.length < 64 && !personBlocked,
          )
          return {
            message: matched
              ? personBlocked
                ? `已保留未保存的新建画布草稿；当前画布已包含涉人数据集，未自动追加所选数据集「${matched.name}」。`
                : `已保留未保存的新建画布草稿，未自动替换为所选数据集「${matched.name}」。`
              : '已保留未保存的新建画布草稿，未自动载入所选数据集。',
            actionLabel: canAddMatched ? '添加到当前画布' : undefined,
            onAction:
              canAddMatched && matched && source
                ? () => {
                    add(source, undefined, matched)
                  }
                : undefined,
            onDismiss: () => {
              setDismissedEntryNotice(noticeKey)
            },
          }
        }
      }
    }
    if (
      autoRun &&
      effectiveCanvasId &&
      saved?.id === effectiveCanvasId &&
      !execution.running &&
      !execution.cancelling &&
      !lastRun &&
      !modal &&
      !(hasDatasetDependency && canReadDatasets && query.isPending)
    ) {
      const noticeKey = `autorun:${effectiveCanvasId}`
      if (dismissedEntryNotice === noticeKey) return undefined
      if (!execute) {
        return {
          message: '已从主页打开画布，但当前账号缺少分析执行权限，未能自动运行。',
          onDismiss: () => {
            setDismissedEntryNotice(noticeKey)
          },
        }
      }
      if (draftUnavailable) {
        return {
          message: '检测到已失效的个人草稿，已暂停主页触发的自动运行；请先核对或丢弃草稿后再运行。',
          onDismiss: () => {
            setDismissedEntryNotice(noticeKey)
          },
        }
      }
      if (dirty) {
        const canPreviewDraftNode = !blocked && Boolean(node) && Boolean(port)
        const canSaveAndRun = editable && !saveDisabledReason
        return {
          message: '检测到未保存的个人草稿，已暂停主页触发的自动运行，避免覆盖草稿修改。',
          actionLabel: canPreviewDraftNode ? '预览当前草稿节点' : canSaveAndRun ? '保存并运行正式版' : undefined,
          onAction: canPreviewDraftNode
            ? () => {
                if (node && port) preview(node.id, port)
              }
            : canSaveAndRun
              ? () => {
                  show({ type: 'save', runAfterSave: true })
                }
              : undefined,
          onDismiss: () => {
            setDismissedEntryNotice(noticeKey)
          },
        }
      }
      if (blocked) {
        const reason =
          hint ??
          (!versions && hasDatasetDependency
            ? '缺少数据集读取权限或依赖数据集不可用。'
            : (runDisabledReason ?? '请检查节点配置与依赖条件。'))
        return {
          message: `暂不满足自动运行条件，已暂停主页触发的自动运行：${reason}`,
          onDismiss: () => {
            setDismissedEntryNotice(noticeKey)
          },
        }
      }
    }
    return undefined
  })()

  const effectivePanels = resolveEffectivePanelWidths({
    containerWidth,
    leftVisible: showLibraryPanel && libraryVisible && (containerWidth === 0 || containerWidth >= 640),
    rightVisible:
      (autonomousWorkbenchOpen && Boolean(saved) && (containerWidth === 0 || containerWidth >= 640)) ||
      (!autonomousWorkbenchOpen &&
        !corruptedMessage &&
        planSafe &&
        inspectorOpen &&
        (containerWidth === 0 || containerWidth >= 640)),
    desiredLeft: panelWidths.left,
    desiredRight: panelWidths.right,
  })

  return (
    <div
      ref={observeWidth}
      data-testid="canvas-page-root"
      data-canvas-fullscreen={canvasFullscreen ? 'true' : 'false'}
      className={
        canvasFullscreen
          ? 'fixed inset-0 z-40 flex h-dvh w-dvw min-w-0 flex-col bg-surface text-sm'
          : 'flex h-[calc(100dvh-52px)] min-h-[540px] min-w-0 flex-col bg-surface text-sm'
      }
    >
      <div role="status" aria-live="polite" aria-atomic="true" className="sr-only">
        {liveMessage}
      </div>

      <CanvasHeader
        saved={saved}
        tenant={tenant}
        collapsed={collapsed}
        inspectorOpen={inspectorOpen}
        canToggleLibrary={showLibraryPanel}
        catalogFailed={catalogFailed}
        manage={manage}
        editable={editable}
        execute={execute}
        busy={busy}
        dirty={dirty}
        corruptedMessage={corruptedMessage}
        draftError={draftError}
        draftStatus={draftStatus}
        draftReady={draftReady}
        draftUnavailable={draftUnavailable}
        conflict={conflict}
        pendingDraft={Boolean(pendingDraft)}
        problemCount={problems.length}
        commentCount={commentCounts.total}
        unresolvedCommentCount={commentCounts.unresolved}
        running={execution.running}
        cancelling={execution.cancelling}
        runProgress={
          execution.running && progress.length > 0
            ? {
                completed: progress.filter((item) => item.state === 'succeeded').length,
                total: progress.length,
              }
            : undefined
        }
        density={densityPreference}
        effectiveDensity={effectiveDensity}
        onDensityChange={handleDensityChange}
        fullscreen={canvasFullscreen}
        onToggleFullscreen={() => {
          setCanvasFullscreen((prev) => {
            const next = !prev
            announce(next ? '已进入全屏专注模式，按 Esc 可退出' : '已退出全屏专注模式')
            return next
          })
        }}
        compareReadyCount={branchCompareOptions.length}
        onOpenBranchCompare={
          execute && !comparison
            ? () => {
                show({ type: 'branch_compare', initialLeftKey: key || undefined })
              }
            : undefined
        }
        onOpenVersionHistory={
          saved && !comparison
            ? () => {
                show({ type: 'version_history' })
              }
            : undefined
        }
        onOpenConflictMerge={
          saved && editable && !comparison && !session?.support
            ? () => {
                show({ type: 'conflict_merge' })
              }
            : undefined
        }
        onOpenDeliverableReview={
          saved && !comparison && !session?.support
            ? () => {
                show({ type: 'deliverable_review' })
              }
            : undefined
        }
        onOpenInternalShare={
          saved && (saved.can_reshare ?? (manage && saved.is_owner)) && !comparison && !session?.support
            ? () => {
                show({ type: 'share', item: saved })
              }
            : undefined
        }
        onOpenSubflows={
          editable && !comparison
            ? () => {
                show({ type: 'subflow' })
              }
            : undefined
        }
        useCache={useCache}
        onUseCacheChange={setUseCache}
        nodeNames={headerNodeNames}
        onCachePurged={(purgedCount) => {
          const notice = `已清除 ${formatNumber(purgedCount)} 条画布节点缓存`
          showToast(notice)
          announce(notice)
        }}
        onOpenAutonomousExplore={
          saved && !comparison && !session?.support
            ? () => {
                // 探索工作副本为只读实时预览，自动折叠左侧节点库以免窄视口下挤压画布可视区域
                if (libraryVisible) commands.toggleLibrary.run()
                show({ type: 'autonomous_explore' })
              }
            : undefined
        }
        onOpenModelAccessRecords={
          saved && !comparison && !session?.support
            ? () => {
                openModelAccessRecords()
              }
            : undefined
        }
        commands={commands}
        onToggleLibrary={commands.toggleLibrary.run}
        onToggleInspector={commands.toggleInspector.run}
        onOpenComments={saved ? openCommentsTab : undefined}
        onBackToHub={handleBackToHub}
        onNew={() => {
          requestOpen()
        }}
        onOpenLibrary={() => {
          show({ type: 'library' })
        }}
        onDiscardDraft={() => {
          show({ type: 'discard' })
        }}
        onLocateFirstProblem={() => {
          const first = problems[0]
          if (first?.node_id) {
            locateNode(first.node_id)
            setInspectorTab('props')
            setInspectorOpen(true)
          } else {
            setInspectorTab('problems')
            setInspectorOpen(true)
          }
        }}
        onSaveAndRun={() => {
          show({ type: 'save', runAfterSave: true })
        }}
        onCancelRun={() => {
          action.reset()
          if (lastRun) store.getState().stopRun(lastRun.id, 'cancelled')
          announce('正在取消运行…')
          void execution.cancel()
        }}
      />

      {busy && !modal && (
        <p role="status" className="sr-only">
          {execution.running ? '正在运行分析…' : '正在处理…'}
        </p>
      )}

      {saved && !catalogFailed && !corruptedMessage && !session?.support && (
        <Suspense fallback={null}>
          <CollabPresenceBar
            canvasId={saved.id}
            serverVersion={saved.version}
            selectedNodeId={selected || null}
            canEdit={editable}
            crdtState={crdtState}
            onCrdtReconnect={handleCrdtReconnect}
            privateDraftIsolated={privateDraftIsolated}
            onJoinCollabWithPrivateDraft={editable ? handleJoinCollabWithPrivateDraft : undefined}
            onDiscardPrivateDraftAndJoin={handleDiscardPrivateDraftAndJoin}
            onOpenMergeModal={
              editable
                ? () => {
                    show({ type: 'conflict_merge' })
                  }
                : undefined
            }
          />
        </Suspense>
      )}

      <CanvasBanners
        executionWarning={execution.warning}
        entryNotice={entryNotice}
        conflict={conflict}
        draftError={draftError}
        draftConflictError={draftConflictError}
        validationError={validationError}
        draftReady={draftReady}
        draftUnavailable={draftUnavailable}
        corruptedMessage={corruptedMessage}
        pendingDraft={pendingDraft}
        saved={saved}
        dirty={dirty}
        busy={busy}
        error={error}
        errorAction={
          isRunVersionConflict && saved
            ? {
                label: '刷新并重新加载',
                onAction: () => {
                  action.mutate(async () => {
                    await queryClient.invalidateQueries({
                      predicate: (q) => q.queryKey[0] === '/api/v1/tenant/analysis/datasets',
                    })
                    await load(saved.id, false, false, { abandon: true })
                    announce('已刷新画布与数据集最新版本，请重新运行')
                  })
                },
              }
            : undefined
        }
        hasModal={Boolean(modal)}
        failed={failed}
        pending={pending}
        author={author}
        plan={plan}
        specs={specs}
        onRetrySync={() => {
          store.setState({ draftError: '', draftConflictError: false })
        }}
        onReopen={() => {
          if (!draftReady) {
            store.setState({ draftError: '', draftConflictError: false })
            return
          }
          action.mutate(async () => {
            if (saved) {
              await load(saved.id, false, false, { abandon: true })
              setCrdtResetNonce((n) => n + 1)
            } else
              await drafts.abandonAndOpen(undefined, false, true, undefined, {
                specs: catalog,
                projectId: activeProjectId,
              })
          })
        }}
        onBackToHub={handleBackToHub}
        onSaveAsNew={
          manage && planSafe && !corruptedMessage && Boolean(root) && !hasDatabaseInput
            ? () => {
                show({ type: 'save', saveAsNew: true })
              }
            : undefined
        }
        onDiscard={() => {
          show({ type: 'discard' })
        }}
        onRestorePendingDraft={() => {
          drafts.restorePendingDraft(catalog)
          announce('已恢复个人草稿')
        }}
        onLocateNode={locateNode}
        onInspectPendingPython={(n) => {
          locateNode(n.id)
          if (author && saved?.can_edit && !dirty) show({ type: 'confirm' })
          else configure(n)
        }}
      />

      {catalogFailed ? (
        <section
          role="alert"
          aria-label="节点目录不可用"
          className="flex min-h-0 flex-1 flex-col items-center justify-center gap-3 bg-surface p-6 text-center"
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
          defaultCollapsed={plan.nodes.length === 0}
          autoExpandSignal={dockAutoExpand}
          toggleSignal={dockToggleSignal}
          collapsedSummary={node ? nodeDisplayName(plan, node.id, specs) : undefined}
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
              onExport={
                saved && execute && saved.can_export !== false && !comparison
                  ? (target, output) => {
                      show({ type: 'export', nodeId: target, port: output })
                    }
                  : undefined
              }
              exportDisabled={blocked || busy || execution.running}
              onSaveDerived={
                saved &&
                execute &&
                saved.can_run !== false &&
                saved.can_export !== false &&
                canReadDatasets &&
                !comparison
                  ? (target, output) => {
                      show({ type: 'save_derived', nodeId: target, port: output })
                    }
                  : undefined
              }
              saveDerivedDisabled={blocked || busy || execution.running}
              onOpenBranchCompare={
                execute && !comparison
                  ? (leftKey) => {
                      show({ type: 'branch_compare', initialLeftKey: leftKey })
                    }
                  : undefined
              }
              onQuickChartChange={editable && !busy && planSafe && !comparison ? handleQuickChartChange : undefined}
              onCreateBranchFromSelection={
                editable && !busy && planSafe && !comparison ? handleCreateBranchFromSelection : undefined
              }
              diffContextBase={diffContextBase}
              prepareExcelForNode={prepareExcelForNode}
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
            {showLibraryPanel && (
              <>
                <aside
                  id="canvas-library"
                  aria-label="节点库"
                  style={{ '--canvas-left-width': `${String(effectivePanels.left)}px` } as React.CSSProperties}
                  className={`${libraryVisible ? 'flex' : 'hidden'} max-h-48 min-h-0 min-w-0 shrink-0 flex-col overflow-hidden border-b border-separator bg-surface p-2.5 @min-[640px]:max-h-none @min-[640px]:w-(--canvas-left-width,216px) @min-[640px]:border-e @min-[640px]:border-b-0`}
                >
                  <NodeLibrary
                    specs={specs}
                    add={add}
                    disabled={busy || !editable || plan.nodes.length >= 64}
                    activeInfo={info}
                    headerSlot={datasetSlot}
                  />
                </aside>
                {libraryVisible && (
                  <CanvasPanelResizer
                    side="left"
                    value={effectivePanels.left}
                    min={MIN_LEFT_PANEL_WIDTH}
                    max={effectivePanels.maxLeft}
                    defaultWidth={DEFAULT_LEFT_PANEL_WIDTH}
                    label="调整左侧节点库宽度"
                    testId="canvas-left-resize-handle"
                    className="hidden @min-[640px]:flex"
                    onChange={updateLeftPanelWidth}
                    onCommit={commitLeftPanelWidth}
                  />
                )}
              </>
            )}

            <section
              aria-label="分析计划"
              className="relative flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden bg-surface"
            >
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
                    <div className="flex flex-wrap items-center justify-between gap-2 border-b border-separator px-3 py-1.5 text-xs">
                      <span>已暂存候选方案（仅本次编辑）</span>
                      <div className="flex items-center gap-1">
                        <Button
                          size="sm"
                          variant="outline"
                          onPress={() => {
                            store.setState({ comparison: branch })
                          }}
                        >
                          对比暂存方案
                        </Button>
                        <Button
                          size="sm"
                          variant="ghost"
                          onPress={() => {
                            store.setState({ branch: undefined })
                          }}
                        >
                          移除暂存方案
                        </Button>
                      </div>
                    </div>
                  )}
                  {comparison && diff ? (
                    <>
                      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-separator px-3 py-1.5 text-xs">
                        <strong>{comparison === branch ? '暂存方案对比' : '提案差异'}</strong>
                        <span className="text-muted">仅预览，当前草稿未改变</span>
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
                            density={effectiveDensity}
                            onZoomChange={handleZoomChange}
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
                  ) : showAutonomousCanvasPreview && autonomousLive && autonomousPreviewDiff ? (
                    <>
                      <div
                        data-testid="autonomous-canvas-preview-banner"
                        className="flex flex-wrap items-center justify-between gap-1.5 border-b border-accent-border bg-accent-soft/55 px-3 py-1.5 text-xs"
                      >
                        <div className="flex min-w-0 flex-wrap items-center gap-1.5">
                          <Compass className="size-4 shrink-0 text-accent" aria-hidden="true" />
                          <strong className="text-foreground">隔离工作副本实时预览</strong>
                          <Chip
                            size="sm"
                            variant="soft"
                            color="success"
                            data-testid="autonomous-official-unchanged-chip"
                          >
                            正式画布 v{formatNumber(saved?.version ?? autonomousLive.task.base_canvas_version)} 未改动
                          </Chip>
                          {autonomousLive.streaming ? (
                            <Chip
                              size="sm"
                              variant="soft"
                              color="accent"
                              data-testid="canvas-preview-streaming-chip"
                              className="tabular-nums"
                            >
                              实时推进第{' '}
                              {formatNumber(autonomousLive.activeStepNo ?? autonomousLive.task.used_steps + 1)} 步
                            </Chip>
                          ) : (
                            <Chip
                              size="sm"
                              variant="soft"
                              color={
                                autonomousLive.task.status === 'paused' ||
                                autonomousLive.task.status === 'budget_exhausted'
                                  ? 'warning'
                                  : autonomousLive.task.status === 'completed'
                                    ? 'success'
                                    : autonomousLive.task.status === 'failed'
                                      ? 'danger'
                                      : 'default'
                              }
                              data-testid="canvas-preview-status-chip"
                            >
                              {autonomousLive.task.status === 'running'
                                ? '探索中'
                                : autonomousLive.task.status === 'paused'
                                  ? '已暂停'
                                  : autonomousLive.task.status === 'completed'
                                    ? '已完成'
                                    : autonomousLive.task.status === 'stopped'
                                      ? '已终止'
                                      : autonomousLive.task.status === 'budget_exhausted'
                                        ? '预算已耗尽'
                                        : '失败'}
                            </Chip>
                          )}
                          <span className="text-muted tabular-nums" data-testid="canvas-preview-metrics">
                            新增 {formatNumber(autonomousAddedNodeCount)} 节点 · 步数{' '}
                            {formatNumber(autonomousLive.task.used_steps)}/{formatNumber(autonomousLive.task.max_steps)}
                          </span>
                        </div>
                        <div className="flex flex-wrap items-center gap-1.5">
                          {autonomousLive.task.status === 'running' && (
                            <Button
                              size="sm"
                              variant="outline"
                              data-testid="canvas-preview-pause-btn"
                              isDisabled={!autonomousLive.canExecute || autonomousLive.mutating}
                              onPress={autonomousLive.controls.pause}
                            >
                              <Pause className="size-3.5" aria-hidden="true" />
                              暂停
                            </Button>
                          )}
                          {autonomousLive.task.status === 'paused' && (
                            <Button
                              size="sm"
                              variant="primary"
                              data-testid="canvas-preview-resume-btn"
                              isDisabled={!autonomousLive.canExecute || autonomousLive.mutating}
                              onPress={autonomousLive.controls.resume}
                            >
                              <Play className="size-3.5" aria-hidden="true" />
                              恢复
                            </Button>
                          )}
                          {(autonomousLive.task.status === 'running' || autonomousLive.task.status === 'paused') && (
                            <Button
                              size="sm"
                              variant="danger-soft"
                              data-testid="canvas-preview-stop-btn"
                              isDisabled={!autonomousLive.canExecute || autonomousLive.mutating}
                              onPress={autonomousLive.controls.stop}
                            >
                              <Square className="size-3" aria-hidden="true" />
                              终止
                            </Button>
                          )}
                          <Button
                            size="sm"
                            variant="outline"
                            data-testid="canvas-preview-undo-btn"
                            isDisabled={
                              !autonomousLive.canExecute ||
                              autonomousLive.mutating ||
                              autonomousLive.streaming ||
                              !autonomousLive.hasCompletedStep
                            }
                            onPress={autonomousLive.controls.undo}
                          >
                            <RotateCcw className="size-3.5" aria-hidden="true" />
                            撤销上一步
                          </Button>
                          <Button
                            size="sm"
                            variant="secondary"
                            data-testid="canvas-preview-apply-draft-btn"
                            isDisabled={
                              !autonomousLive.canApplyDraft || autonomousLive.mutating || autonomousLive.streaming
                            }
                            onPress={autonomousLive.controls.applyDraft}
                          >
                            <FileCheck2 className="size-3.5" aria-hidden="true" />
                            应用到个人草稿
                          </Button>
                          <Button
                            size="sm"
                            variant="ghost"
                            data-testid="canvas-preview-exit-btn"
                            onPress={() => {
                              setAutonomousPreviewDismissedForTask(autonomousLive.task.id)
                            }}
                          >
                            退出预览
                          </Button>
                        </div>
                      </div>
                      <div className="relative min-h-0 flex-1" data-testid="autonomous-canvas-preview-stage">
                        <div className="absolute inset-0">
                          <CanvasGraph
                            key={`autonomous-preview-${saved?.id ?? ''}-${autonomousLive.task.id}`}
                            specs={specs}
                            draft={{ ...current, plan: autonomousPreviewDiff.plan }}
                            density={effectiveDensity}
                            onZoomChange={handleZoomChange}
                            fitRequest={autonomousPreviewFitRequest}
                            revealRequest={revealRequest}
                            diff={autonomousPreviewDiff}
                            results={{}}
                            progress={autonomousPreviewProgress}
                            disabled
                            edit={() => {}}
                            select={() => {}}
                            datasets={datasets}
                            schema={known}
                            issues={[]}
                            drop={() => {}}
                            configure={() => {}}
                          />
                        </div>
                        {autonomousLive.streaming && (
                          <div
                            role="status"
                            aria-live="polite"
                            data-testid="autonomous-canvas-live-pill"
                            className="pointer-events-none absolute inset-x-0 bottom-3 z-20 flex justify-center px-3"
                          >
                            <div className="pointer-events-auto flex items-center gap-2 rounded-md border border-accent-border bg-overlay px-3 py-1.5 text-xs text-foreground shadow-overlay">
                              <Spinner size="sm" />
                              <span className="font-medium tabular-nums">
                                正在流式推进第{' '}
                                {formatNumber(autonomousLive.activeStepNo ?? autonomousLive.task.used_steps + 1)} 步…
                              </span>
                              <Button
                                size="sm"
                                variant="outline"
                                data-testid="canvas-live-pill-pause-btn"
                                isDisabled={!autonomousLive.canExecute || autonomousLive.mutating}
                                onPress={autonomousLive.controls.pause}
                              >
                                暂停
                              </Button>
                              <Button
                                size="sm"
                                variant="danger-soft"
                                data-testid="canvas-live-pill-stop-btn"
                                isDisabled={!autonomousLive.canExecute || autonomousLive.mutating}
                                onPress={autonomousLive.controls.stop}
                              >
                                终止
                              </Button>
                            </div>
                          </div>
                        )}
                      </div>
                    </>
                  ) : plan.nodes.length > 0 ? (
                    <>
                      {autonomousWorkbenchOpen && autonomousLive && autonomousPreviewDismissed && (
                        <div className="flex shrink-0 items-center justify-between gap-2 border-b border-separator bg-surface-secondary/50 px-3 py-1.5 text-xs">
                          <span className="text-muted">当前查看正式画布（自主探索工作副本预览已暂时隐藏）</span>
                          <Button
                            size="sm"
                            variant="outline"
                            data-testid="canvas-preview-reopen-btn"
                            onPress={() => {
                              setAutonomousPreviewDismissedForTask(null)
                            }}
                          >
                            <Eye className="size-3.5" aria-hidden="true" />
                            切回工作副本预览
                          </Button>
                        </div>
                      )}
                      <div className="relative min-h-0 flex-1">
                        <div className="absolute inset-0">
                          <CanvasGraph
                            specs={specs}
                            draft={current}
                            density={effectiveDensity}
                            onZoomChange={handleZoomChange}
                            fitRequest={autonomousPreviewFitRequest}
                            revealRequest={revealRequest}
                            saved={saved}
                            sqlPending={sqlPending}
                            results={visibleResults}
                            stale={stale}
                            progress={progress}
                            disabled={busy || !editable}
                            edit={edit}
                            select={select}
                            onClearSelection={() => {
                              if (selected) select('')
                            }}
                            datasets={datasets}
                            schema={known}
                            preview={blocked ? undefined : preview}
                            issues={problems}
                            drop={add}
                            configure={configure}
                            onCloneComparisonBranch={
                              editable && !busy && planSafe ? handleCloneComparisonBranch : undefined
                            }
                            onDeleteNode={requestDeleteNode}
                            onAutoLayout={runAutoLayout}
                            onUndo={commands.undo.run}
                            onRedo={commands.redo.run}
                            canUndo={commands.undo.enabled}
                            canRedo={commands.redo.enabled}
                            onAnnounce={announce}
                            onToast={showToast}
                            collabPeers={crdtState.status === 'connected' ? crdtState.peers : undefined}
                            onCanvasCursorMove={crdtCanvasId ? handleCanvasCursorMove : undefined}
                            onDraggingNodeChange={crdtCanvasId ? handleDraggingNodeChange : undefined}
                          />
                        </div>
                        {toastMessage && !error && !corruptedMessage && (
                          <div className="pointer-events-none absolute inset-x-0 bottom-3 z-20 flex justify-center px-3">
                            <div className="pointer-events-auto flex max-w-md items-center gap-2 rounded-md border border-separator bg-overlay px-3 py-1.5 text-xs text-foreground shadow-overlay">
                              <span className="truncate">{toastMessage}</span>
                              <Button
                                size="sm"
                                variant="ghost"
                                isIconOnly
                                className="size-5 min-w-5"
                                aria-label="关闭提示"
                                onPress={() => {
                                  setToastMessage('')
                                }}
                              >
                                <X size={12} aria-hidden />
                              </Button>
                            </div>
                          </div>
                        )}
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
                          ? '从左侧选择数据集或拖入空白数据源，连线后双击配置；选中节点后可直接按 Delete 或右键删除。'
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

            {autonomousWorkbenchOpen && saved ? (
              <>
                <CanvasPanelResizer
                  side="right"
                  value={effectivePanels.right}
                  min={MIN_RIGHT_PANEL_WIDTH}
                  max={effectivePanels.maxRight}
                  defaultWidth={DEFAULT_RIGHT_PANEL_WIDTH}
                  label="调整右侧自主探索面板宽度"
                  testId="canvas-right-resize-handle"
                  className="hidden @min-[640px]:flex"
                  onChange={updateRightPanelWidth}
                  onCommit={commitRightPanelWidth}
                />
                <Suspense
                  fallback={
                    <aside className="flex w-full shrink-0 items-center justify-center border-s border-separator bg-surface p-6 text-xs text-muted @min-[640px]:w-(--canvas-right-width,376px)">
                      <Spinner size="sm" />
                    </aside>
                  }
                >
                  <AutonomousExploreDrawer
                    isOpen
                    presentation="side"
                    panelWidth={effectivePanels.right}
                    onClose={() => {
                      setAutonomousLive(null)
                      setAutonomousPreviewDismissedForTask(null)
                      show(null)
                    }}
                    canvasId={saved.id}
                    canvasName={saved.name}
                    projectId={saved.project_id ?? activeProjectId}
                    tenant={tenant}
                    canExecute={execute}
                    canApplyDraft={editable && !busy}
                    onLocateNode={locateNode}
                    currentPlanDigest={currentFormalPlanDigest}
                    savedCanvasVersion={saved.version}
                    isDraftDirty={dirty}
                    canvasNodeIds={currentNodeIds}
                    isWorkingPlanPreview={showAutonomousCanvasPreview}
                    previewTaskId={showAutonomousCanvasPreview ? (autonomousLive?.task.id ?? null) : null}
                    previewWorkingPlanJson={showAutonomousCanvasPreview ? autonomousLive?.task.working_plan_json : null}
                    onOpenModelAccessRecords={openModelAccessRecords}
                    onSwitchToChatMode={(nextMode) => {
                      setAiWorkMode(nextMode)
                      setAutonomousLive(null)
                      setAutonomousPreviewDismissedForTask(null)
                      show(null)
                      setInspectorOpen(true)
                      setInspectorTab('ai')
                    }}
                    onPreviewStateChange={setAutonomousLive}
                    onAppliedDraft={async () => {
                      await load(saved.id, false, false, { readDraft: true })
                      setAutonomousPreviewDismissedForTask(autonomousLive?.task.id ?? null)
                      showToast('已将自主探索工作副本应用到个人草稿（正式画布未改动）')
                      announce('已将自主探索工作副本应用到个人草稿')
                    }}
                  />
                </Suspense>
              </>
            ) : (
              !corruptedMessage &&
              planSafe && (
                <>
                  {inspectorOpen && (
                    <CanvasPanelResizer
                      side="right"
                      value={effectivePanels.right}
                      min={MIN_RIGHT_PANEL_WIDTH}
                      max={effectivePanels.maxRight}
                      defaultWidth={DEFAULT_RIGHT_PANEL_WIDTH}
                      label="调整右侧属性面板宽度"
                      testId="canvas-right-resize-handle"
                      className="hidden @min-[640px]:flex"
                      onChange={updateRightPanelWidth}
                      onCommit={commitRightPanelWidth}
                    />
                  )}
                  <NodeInspector
                    hidden={!inspectorOpen}
                    panelWidth={effectivePanels.right}
                    saved={saved}
                    specs={specs}
                    formulaFunctions={formulaFunctions}
                    draft={current}
                    datasets={datasets}
                    schema={known}
                    results={visibleResults}
                    issues={problems}
                    editable={editable && (node?.type !== 'python' || author)}
                    busy={busy}
                    activeTab={inspectorTab}
                    onTabChange={setInspectorTab}
                    comparisonActive={Boolean(comparison)}
                    runs={recentRuns}
                    runsLoading={runsQuery.isFetching}
                    onRefreshRuns={
                      saved
                        ? () => {
                            void refetchRuns()
                          }
                        : undefined
                    }
                    excelSession={
                      execute
                        ? {
                            cachedFiles: excel.cachedFiles,
                            onConfigure: async (nodeId) => {
                              try {
                                const columns = await excel.configureNode(plan, nodeId, catalog)
                                if (columns) {
                                  const latestDraft = store.getState().current
                                  const currentNode = latestDraft.plan.nodes.find((n) => n.id === nodeId)
                                  if (currentNode && currentNode.type === 'excel' && editable) {
                                    edit(updateNode(latestDraft, { ...currentNode, config: { columns } }))
                                  }
                                  const label = nodeDisplayName(plan, nodeId, specs)
                                  const notice = `已挂载本地表格到「${label}」（${formatNumber(Object.keys(columns).length)} 列），可直接连接下游节点并实时预览`
                                  showToast(notice)
                                  announce(notice)
                                }
                              } catch (err) {
                                const message = err instanceof Error ? err.message : '无法打开表格文件选择弹窗'
                                showToast(message)
                                announce(message)
                              }
                            },
                            onOpenManualTable: editable
                              ? (nodeId) => {
                                  show({ type: 'manual_table', targetNodeId: nodeId })
                                }
                              : undefined,
                            onClear: (nodeId) => {
                              excel.clearNode(nodeId)
                              showToast('已清除本页表格文件引用')
                              announce('已清除本页表格文件引用')
                            },
                            onPreview: blocked
                              ? undefined
                              : (nodeId) => {
                                  preview(nodeId, 'output')
                                },
                          }
                        : undefined
                    }
                    aiPanel={
                      !session?.support && tenant && can('ai:assistant:use') && can('analysis:dataset:read') ? (
                        <Suspense fallback={<p role="status">正在加载分析对话…</p>}>
                          <AnalysisChatPanel
                            sessionManager={sessionManager}
                            tenant={tenant}
                            embedded
                            workMode={aiWorkMode}
                            onChangeWorkMode={setAiWorkMode}
                            onSwitchToAutonomous={
                              saved && !comparison && !session?.support
                                ? () => {
                                    if (libraryVisible) commands.toggleLibrary.run()
                                    show({ type: 'autonomous_explore' })
                                  }
                                : undefined
                            }
                          />
                        </Suspense>
                      ) : (
                        <p className="text-xs text-muted">分析对话需要助手使用、画布读取和数据集读取权限。</p>
                      )
                    }
                    unresolvedCommentCount={commentCounts.unresolved}
                    commentsPanel={
                      <NodeCommentsPanel
                        canvasId={saved?.id}
                        tenant={tenant}
                        plan={plan}
                        specs={specs}
                        selectedNodeId={selected || undefined}
                        savedNodeIds={savedNodeIds}
                        enabled={canRead}
                        onLocateNode={locateNode}
                        onRevoked={handleRevokedAccess}
                        onCountsChange={handleCommentCountsChange}
                      />
                    }
                    onCommit={(next, options) => {
                      edit(next, undefined, options)
                    }}
                    projectId={activeProjectId}
                    onOpenSubflowPicker={
                      editable && !comparison
                        ? (nodeId) => {
                            show({ type: 'subflow', replaceNodeId: nodeId })
                          }
                        : undefined
                    }
                    onOpenModal={configure}
                    onLocateNode={locateNode}
                    onCollapse={() => {
                      setInspectorOpen(false)
                    }}
                    onToast={showToast}
                  />
                </>
              )
            )}
          </div>
        </Workbench>
      )}

      {modal?.type === 'shortcuts' && <ShortcutsDialog close={close} />}

      {modal?.type === 'palette' && (
        <CommandPalette
          commands={commands}
          specs={specs}
          canAddNodes={editable && !busy && plan.nodes.length < 64}
          onAddNode={(spec) => {
            add(spec)
          }}
          onClose={close}
        />
      )}

      {modal?.type === 'manual_table' && (
        <Suspense fallback={null}>
          <ManualTableBuilderModal
            key={`${tenant}:${String(sessionVersion)}:${saved?.id ?? 'new'}:${modal.targetNodeId ?? ''}`}
            open
            scopeKey={`${tenant}:${String(sessionVersion)}:${saved?.id ?? 'new'}`}
            allowTemp={editable && execute && Boolean(specs.excel)}
            allowPersistent={can('analysis:dataset:manage')}
            defaultDestination={modal.targetNodeId ? 'temp' : undefined}
            targetNodeLabel={modal.targetNodeId ? nodeDisplayName(plan, modal.targetNodeId, specs) : undefined}
            projects={projects}
            defaultProjectId={activeProjectId ?? null}
            onClose={close}
            onBindTemp={(binding, columns) => {
              const liveSession = sessionManager.store.getState()
              if (liveSession.session?.tenant?.tenant_id !== tenant || liveSession.sessionVersion !== sessionVersion) {
                return
              }
              const latestState = store.getState()
              if ((latestState.saved?.id ?? 'new') !== (saved?.id ?? 'new')) return
              const latestDraft = latestState.current
              const targetId = modal.targetNodeId
              const existing = targetId ? latestDraft.plan.nodes.find((n) => n.id === targetId) : undefined
              if (existing && existing.type === 'excel') {
                // 仅将列结构写入画布节点配置，临时单元格数据留在页内内存 excel.cachedFiles，绝不落盘或写入持久草稿
                excel.bindManualTable(existing.id, { ...binding, nodeId: existing.id })
                edit({
                  ...updateNode(latestDraft, { ...existing, config: { columns } }),
                  port: specs.excel?.primary ?? 'output',
                })
                const label = nodeDisplayName(latestDraft.plan, existing.id, specs)
                const notice = `已将手工表格绑定到临时节点「${label}」（零落盘 · ${formatNumber(Object.keys(columns).length)} 列）`
                showToast(notice)
                announce(notice)
                return
              }
              const excelSpec = specs.excel
              if (!excelSpec || latestDraft.plan.nodes.length >= 64) return
              const placed = placeNode({ ...latestDraft, port: undefined }, excelSpec)
              const createdNode = placed.plan.nodes.find((n) => n.id === placed.selected)
              if (createdNode && createdNode.type === 'excel') {
                excel.bindManualTable(createdNode.id, { ...binding, nodeId: createdNode.id })
                edit({
                  ...updateNode(placed, { ...createdNode, config: { columns } }),
                  port: excelSpec.primary,
                })
                requestFit((n) => n + 1)
                const notice = `已新增手工临时表格节点（零落盘 · ${formatNumber(Object.keys(columns).length)} 列），可直接连线分析`
                showToast(notice)
                announce(notice)
              }
            }}
            onCreatedDataset={(created) => {
              const liveSession = sessionManager.store.getState()
              if (liveSession.session?.tenant?.tenant_id !== tenant || liveSession.sessionVersion !== sessionVersion) {
                return
              }
              const latestState = store.getState()
              if ((latestState.saved?.id ?? 'new') !== (saved?.id ?? 'new')) return
              void queryClient.invalidateQueries({
                queryKey: withTenantQueryKey(getListAnalysisDatasetsQueryKey(datasetParams), tenant),
              })
              void query.refetch()
              const latestDraft = latestState.current
              if (editable && source && latestDraft.plan.nodes.length < 64) {
                const placed = placeNode({ ...latestDraft, port: undefined }, source)
                const createdNode = placed.plan.nodes.find((n) => n.id === placed.selected)
                if (createdNode && createdNode.type === 'dataset') {
                  edit({
                    ...updateNode(placed, {
                      ...createdNode,
                      label: created.name,
                      config: { dataset_id: created.id },
                    }),
                    port: source.primary,
                  })
                  requestFit((n) => n + 1)
                }
              }
              const notice = `已将手工表格保存为持久文件数据集「${created.name}」`
              showToast(notice)
              announce(notice)
            }}
          />
        </Suspense>
      )}

      {modal?.type === 'edit' && planSafe && (
        <NodeEditor
          specs={specs}
          formulaFunctions={formulaFunctions}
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
          isStale={stale.has(modal.node.id)}
          close={close}
          pending={needsConfirmation(modal.node, saved)}
          readOnly={!editable || (modal.node.type === 'python' && !author)}
          apply={(next, proposal, options) => {
            edit(next, proposal)
            if (!options?.keepOpen) close()
          }}
        />
      )}
      {modal?.type === 'remove' && removeTargetNode && (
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
                    const removedName = nodeDisplayName(plan, removeTargetNode.id, specs)
                    const next = removeNodeOnly({ ...current, selected: removeTargetNode.id })
                    edit(next)
                    if (next.selected) requestReveal({ id: next.selected })
                    announce(`已删除节点「${removedName}」，下游节点已保留为待连线`)
                    close()
                  },
                }
              : undefined
          }
          submit={() => {
            const removedCount = affectedNodes.length
            const next = removeBranch({ ...current, selected: removeTargetNode.id })
            edit(next)
            if (next.selected) requestReveal({ id: next.selected })
            announce(`已删除 ${formatNumber(removedCount)} 个节点，可通过撤销恢复`)
            close()
          }}
        >
          <p>
            即将删除节点「{nodeDisplayName(plan, removeTargetNode.id, specs)}」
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
              setToastMessage('')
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
          item={modal.saveAsNew ? undefined : saved}
          projects={projects}
          initialProjectId={modal.saveAsNew ? (saved?.project_id ?? initialProjectId) : initialProjectId}
          title={modal.saveAsNew ? '另存为新画布' : modal.runAfterSave ? '保存并运行正式版' : '保存画布'}
          actionLabel={modal.saveAsNew ? '另存为新画布' : modal.runAfterSave ? '保存并运行' : '保存'}
          initialName={modal.saveAsNew ? (saved?.name ? `${saved.name.slice(0, 74)}（副本）` : '画布副本') : undefined}
          plan={plan}
          specs={specs}
          parameters={parameters}
          sql={plan.nodes.filter((n) => n.type === 'sql').filter((n) => sqlPending?.includes(n.id))}
          submit={(name, is_recipe, confirmed, selectedProjectId, note) => {
            action.mutate(async () => {
              const issue = validateDraft(current, specs)
              if (issue) throw new Error(issue)
              const draft_revision = modal.saveAsNew ? undefined : await drafts.flush()
              const nextProjectId = modal.saveAsNew
                ? (selectedProjectId ?? undefined)
                : saved
                  ? (saved.project_id ?? undefined)
                  : (selectedProjectId ?? undefined)
              const response = await saveAnalysisCanvas({
                sql_confirmations: Object.fromEntries(
                  await Promise.all(confirmed.map(async (n) => [n.id, await codeDigest(n.config.sql)] as const)),
                ),
                proposal_id: modal.saveAsNew ? undefined : proposalId,
                draft_revision,
                id: modal.saveAsNew ? undefined : saved?.id,
                version: modal.saveAsNew ? undefined : saved?.version,
                project_id: nextProjectId,
                name,
                ...(note ? { note } : {}),
                is_recipe,
                parameters,
                definition: plan,
              })
              if (response.status !== 200) throw new Error('保存失败')
              await queryClient.invalidateQueries({
                predicate: (q) => q.queryKey[0] === '/api/v1/tenant/analysis/canvases',
              })
              await load(response.data.id, true, Boolean(modal.runAfterSave), { readDraft: false })
              announce(modal.saveAsNew ? '已另存为新画布' : '画布已正式保存')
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
        <InternalShareModal
          isOpen
          assetType="canvas"
          assetId={modal.item.id}
          assetName={modal.item.name}
          onClose={() => {
            show(null)
          }}
          onSaved={(changed) => {
            const item = modal.item
            if (saved?.id === item.id) {
              if (!dirty) {
                void load(item.id, true, false, { readDraft: true })
              } else if (saved.version === item.version) {
                store.getState().clearRun()
                store.setState({
                  saved: {
                    ...saved,
                    version: changed.asset_version,
                    share_count: (changed.items ?? []).length,
                  },
                })
              }
            }
            showToast(`已更新「${item.name}」的内部分享配置`)
            announce('已更新内部分享配置')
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
      {modal?.type === 'export' &&
        saved &&
        (() => {
          const portRun = resolveOfficialPortRun(modal.nodeId, modal.port)
          const requiredParamNames = requiredParametersForNode(plan, parameters, modal.nodeId)
          return (
            <ExportModal
              isOpen
              onClose={() => {
                show(null)
              }}
              canvasId={saved.id}
              canvasName={saved.name}
              canvasVersion={saved.version}
              nodeId={modal.nodeId}
              nodeLabel={nodeDisplayName(plan, modal.nodeId, specs)}
              port={modal.port}
              parameters={portRun?.parameters}
              missingRunParameters={requiredParamNames.length > 0 && !portRun}
              requiredParameterNames={requiredParamNames}
              plan={plan}
              hasUnsavedChanges={dirty}
            />
          )
        })()}
      {modal?.type === 'save_derived' &&
        saved &&
        (() => {
          const portRun = resolveOfficialPortRun(modal.nodeId, modal.port)
          const requiredParamNames = requiredParametersForNode(plan, parameters, modal.nodeId)
          return (
            <SaveDerivedModal
              isOpen
              onClose={() => {
                show(null)
              }}
              canvasId={saved.id}
              canvasName={saved.name}
              canvasVersion={saved.version}
              canvasProjectId={saved.project_id}
              projects={projects}
              nodeId={modal.nodeId}
              nodeLabel={nodeDisplayName(plan, modal.nodeId, specs)}
              port={modal.port}
              parameters={portRun?.parameters}
              missingRunParameters={requiredParamNames.length > 0 && !portRun}
              requiredParameterNames={requiredParamNames}
              plan={plan}
              hasUnsavedChanges={dirty}
              onCreated={() => {
                void queryClient.invalidateQueries({
                  predicate: (q) => q.queryKey[0] === '/api/v1/tenant/analysis/datasets',
                })
                showToast('已保存为派生数据集并物化快照')
                announce('已保存为派生数据集')
              }}
            />
          )
        })()}
      {modal?.type === 'branch_compare' && (
        <BranchCompareDrawer
          isOpen
          onClose={() => {
            show(null)
          }}
          options={branchCompareOptions}
          initialLeftKey={modal.initialLeftKey}
          plan={plan}
          specs={specs}
          datasets={datasets}
        />
      )}
      {modal?.type === 'version_history' && saved && (
        <VersionHistoryDrawer
          isOpen
          onClose={() => {
            show(null)
          }}
          canvasId={saved.id}
          canvasName={saved.name}
          currentVersion={saved.version}
          canRollback={editable && !busy}
          hasUnsavedChanges={dirty}
          onRolledBack={async (result) => {
            await queryClient.invalidateQueries({
              predicate: (q) => q.queryKey[0] === '/api/v1/tenant/analysis/canvases',
            })
            await load(saved.id, false, false, { abandon: true, readDraft: false })
            setCrdtResetNonce((n) => n + 1)
            showToast(
              `已安全回滚至 v${formatNumber(result.restored_from_version)}（新版本 v${formatNumber(result.new_version)}）`,
            )
            announce(`画布已安全回滚，新版本号 v${formatNumber(result.new_version)}`)
          }}
        />
      )}
      {modal?.type === 'subflow' && (
        <SubflowModal
          isOpen
          onClose={() => {
            show(null)
          }}
          projectId={activeProjectId}
          plan={plan}
          planParameters={parameters}
          specs={specs}
          canInsert={editable && !busy && (Boolean(modal.replaceNodeId) || plan.nodes.length < 64)}
          insertButtonLabel={modal.replaceNodeId ? '绑定到此节点' : '插入画布'}
          onInsertSubflow={(item, insertOptions) => {
            handleInsertSubflow(item, modal.replaceNodeId, insertOptions)
          }}
        />
      )}
      {modal?.type === 'conflict_merge' && saved && (
        <Suspense fallback={null}>
          <CanvasConflictMergeModal
            isOpen
            canvasId={saved.id}
            baseVersion={saved.version}
            localName={saved.name}
            localDefinition={plan as unknown as Record<string, unknown>}
            localParameters={parameters as unknown as Array<Record<string, unknown>>}
            onClose={() => {
              show(null)
            }}
            onMerged={(result) => {
              void (async () => {
                await queryClient.invalidateQueries({
                  predicate: (q) => q.queryKey[0] === '/api/v1/tenant/analysis/canvases',
                })
                await load(saved.id, false, false, { abandon: true, readDraft: false })
                setCrdtResetNonce((n) => n + 1)
                show(null)
                const msg = result.python_confirmations_cleared
                  ? `三方合并已落盘至 v${formatNumber(result.merged_version)}；Python 节点已重置签章，请重新确认后再运行`
                  : `三方合并已落盘至 v${formatNumber(result.merged_version)}`
                showToast(msg)
                announce(msg)
              })()
            }}
          />
        </Suspense>
      )}
      {modal?.type === 'deliverable_review' && saved && (
        <Suspense fallback={null}>
          <DeliverableReviewsDrawer
            isOpen
            targetKind="canvas"
            targetId={saved.id}
            targetTitle={saved.name}
            canSubmit={editable && manage}
            onClose={() => {
              show(null)
            }}
          />
        </Suspense>
      )}
      {modelAccessModal && (
        <Suspense fallback={null}>
          <ModelAccessRecordsModal
            key={`${tenant}:${accountId ?? ''}:${session?.employee?.employee_id ?? ''}:${String(sessionVersion)}:${modelAccessModal.canvasId ?? ''}:${modelAccessModal.taskId ?? ''}:${modelAccessModal.conversationId ?? ''}`}
            isOpen
            tenant={tenant}
            actorKey={`${accountId ?? ''}:${session?.employee?.employee_id ?? ''}:${String(sessionVersion)}`}
            canvasId={modelAccessModal.canvasId ?? saved?.id}
            canvasName={saved?.name}
            taskId={modelAccessModal.taskId}
            conversationId={modelAccessModal.conversationId}
            onClose={() => {
              setModelAccessModal(null)
            }}
          />
        </Suspense>
      )}
    </div>
  )
}
