import { Alert, AlertDialog, Button, Card, Input, Label, Skeleton, TextField } from '@heroui/react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import {
  ArrowLeft,
  ArrowRight,
  ClipboardCheck,
  Columns2,
  ExternalLink,
  Filter,
  GripVertical,
  LayoutDashboard,
  LayoutGrid,
  Link2,
  Lock,
  Maximize2,
  Minimize2,
  Pencil,
  Plus,
  RefreshCw,
  Save,
  Share2,
  ShieldAlert,
  SlidersHorizontal,
  Sparkles,
  Trash2,
  Users,
  X,
} from 'lucide-react'
import {
  type CSSProperties,
  type KeyboardEvent as ReactKeyboardEvent,
  type PointerEvent as ReactPointerEvent,
  lazy,
  Suspense,
  useEffect,
  useMemo,
  useRef,
  useState,
} from 'react'
import { useStore } from 'zustand'

import {
  DashboardGlobalFilterKind,
  DashboardWidgetWidgetType,
  type DashboardCreate,
  type DashboardDataQuery,
  type DashboardGlobalFilter,
  type DashboardItem,
  type DashboardProposalResponse,
  type DashboardUpdate,
  type DashboardWidget,
  type DashboardWidgetData,
  type Scalar,
} from '@/api/generated/model'
import {
  getGetAnalysisDashboardQueryKey,
  getListAnalysisCanvasesQueryKey,
  getListAnalysisDashboardsQueryKey,
  getListAnalysisProjectsQueryKey,
  queryAnalysisDashboardData,
  useCreateAnalysisDashboard,
  useDeleteAnalysisDashboard,
  useGetAnalysisDashboard,
  useListAnalysisCanvases,
  useListAnalysisDashboards,
  useListAnalysisProjects,
  useUpdateAnalysisDashboard,
} from '@/api/generated/react-query/analysis/analysis'
import { KpiCard } from '@/components/charts/KpiCard'
import { ProChip } from '@/components/common/ProChip'
import { ProNumberInput } from '@/components/common/ProNumberInput'
import { DeliverableChart } from '@/features/analysis-deliverables/components/DeliverableChart'
import { DeliverableDataTable } from '@/features/analysis-deliverables/components/DeliverableDataTable'
import { ScopeFilterBar } from '@/features/analysis-deliverables/components/ScopeFilterBar'
import {
  cycleWidgetWidth,
  DASHBOARD_CARD_VISUAL_LABELS,
  getGridColSpanClass,
  resolveVisualTypeFromWidget,
} from '@/features/analysis-deliverables/dashboards/dashboard-helpers'
import {
  autoPackDashboardWidgets,
  clampWidgetPosition,
  DASHBOARD_GRID_COLUMNS,
  moveWidgetToGrid,
  nudgeWidgetWithKeyboard,
  resizeWidgetToGrid,
} from '@/features/analysis-deliverables/dashboards/dashboard-layout'
import { DashboardAiProposeModal } from '@/features/analysis-deliverables/dashboards/DashboardAiProposeModal'
import { DashboardFiltersModal } from '@/features/analysis-deliverables/dashboards/DashboardFiltersModal'
import { DashboardMetaModal } from '@/features/analysis-deliverables/dashboards/DashboardMetaModal'
import { DashboardWidgetModal } from '@/features/analysis-deliverables/dashboards/DashboardWidgetModal'
import {
  buildSessionActorKey,
  clearPendingCanvasBranchHandoff,
  stashPendingCanvasBranchHandoff,
} from '@/features/analysis-deliverables/utils/canvas-branch-handoff'
import { extractMetricDisplay, resolveChartTypeFromConfig } from '@/features/analysis-deliverables/utils/chart-builder'
import { formatDeliverableError } from '@/features/analysis-deliverables/utils/errors'
import {
  buildScopeFilterOptions,
  buildScopeQueryParams,
  resolveScopeLabel,
  SCOPE_ALL,
} from '@/features/analysis-deliverables/utils/scope'
import { formatDateTimeMinute, formatNumber } from '@/lib/format'
import { withTenantQueryKey } from '@/lib/query-client'
import { sessionManager } from '@/lib/session-manager'

const DeliverableReviewsDrawer = lazy(() => import('@/features/analysis-deliverables/DeliverableReviewsDrawer'))
const ExternalShareModal = lazy(() => import('@/features/analysis-deliverables/ExternalShareModal'))
const InternalShareModal = lazy(() => import('@/features/analysis-deliverables/InternalShareModal'))

export interface DashboardsPageProps {
  onOpenCanvas?: (canvasId: string) => void
}

interface LinkageState {
  sourceWidgetId: string
  sourceWidgetTitle: string
  filters: Record<string, Scalar | Scalar[]>
}

interface PointerLayoutSession {
  mode: 'drag' | 'resize'
  widgetId: string
  pointerId: number
  startClientX: number
  startClientY: number
  colWidthPx: number
  rowHeightPx: number
  originX: number
  originY: number
  originW: number
  originH: number
  baseWidgets: DashboardWidget[]
}

function areLinkageValuesEqual(a: Scalar | Scalar[] | undefined, b: Scalar | Scalar[] | undefined): boolean {
  if (Array.isArray(a) && Array.isArray(b)) {
    return a.length === b.length && a.every((item, idx) => item === b[idx])
  }
  return a === b
}

function formatLinkageFilterDisplay(key: string, val: Scalar | Scalar[]): string {
  if (Array.isArray(val)) {
    return `${key} ∈ [${val.map(String).join(', ')}]`
  }
  return `${key} = ${String(val)}`
}

interface DraftDashboardEdits {
  dashboardId: string
  baseVersion: number
  widgets: DashboardWidget[]
  globalFilters: DashboardGlobalFilter[]
}

function buildInitialFilterInputs(filters: readonly DashboardGlobalFilter[]): Record<string, Scalar | null> {
  const values: Record<string, Scalar | null> = {}
  for (const flt of filters) {
    if (flt.default_value !== undefined && flt.default_value !== null) {
      values[flt.filter_id] = flt.default_value
    }
  }
  return values
}

export function DashboardsPage({ onOpenCanvas }: DashboardsPageProps) {
  const queryClient = useQueryClient()
  const session = useStore(sessionManager.store, (state) => state.session)
  const tenantId = session?.tenant?.tenant_id ?? null
  const actorKey = useMemo(() => buildSessionActorKey(session), [session])

  useEffect(() => {
    clearPendingCanvasBranchHandoff()
  }, [actorKey, tenantId])

  const [scope, setScope] = useState<string>(SCOPE_ALL)
  const [keyword, setKeyword] = useState('')
  const [selectedDashboardId, setSelectedDashboardId] = useState<string | null>(null)
  const [draftEdits, setDraftEdits] = useState<DraftDashboardEdits | null>(null)

  const [filterInputs, setFilterInputs] = useState<Record<string, Scalar | null>>({})
  const [appliedFilters, setAppliedFilters] = useState<Record<string, Scalar | null>>({})
  const [linkage, setLinkage] = useState<LinkageState | null>(null)
  const [refreshNonce, setRefreshNonce] = useState(0)

  const [metaModal, setMetaModal] = useState<{ mode: 'create' | 'edit'; target: DashboardItem | null } | null>(null)
  const [widgetModal, setWidgetModal] = useState<{ editing: DashboardWidget | null } | null>(null)
  const [filtersModalOpen, setFiltersModalOpen] = useState(false)
  const [aiProposeModalOpen, setAiProposeModalOpen] = useState(false)
  const [isPresentationMode, setIsPresentationMode] = useState(false)
  const [layoutAnnouncement, setLayoutAnnouncement] = useState('')
  const [activePointerWidgetId, setActivePointerWidgetId] = useState<string | null>(null)
  const [reviewDrawerOpen, setReviewDrawerOpen] = useState(false)
  const [internalShareModalOpen, setInternalShareModalOpen] = useState(false)
  const [shareModalOpen, setShareModalOpen] = useState(false)
  const [deleteTarget, setDeleteTarget] = useState<DashboardItem | null>(null)
  const [feedback, setFeedback] = useState<{ tone: 'success' | 'danger'; message: string } | null>(null)

  const gridRef = useRef<HTMLDivElement>(null)
  const presentationRootRef = useRef<HTMLDivElement>(null)
  const pointerSessionRef = useRef<PointerLayoutSession | null>(null)

  const scopeParams = useMemo(() => buildScopeQueryParams(scope), [scope])

  const projectsQuery = useListAnalysisProjects({
    query: { queryKey: withTenantQueryKey(getListAnalysisProjectsQueryKey(), tenantId) },
  })
  const projects = useMemo(
    () => (projectsQuery.data?.status === 200 ? projectsQuery.data.data.items : []),
    [projectsQuery.data],
  )
  const projectMap = useMemo(() => new Map(projects.map((p) => [p.id, p])), [projects])
  const scopeOptions = useMemo(() => buildScopeFilterOptions(projects), [projects])

  const canvasesQuery = useListAnalysisCanvases(undefined, {
    query: { queryKey: withTenantQueryKey(getListAnalysisCanvasesQueryKey(), tenantId) },
  })
  const canvases = useMemo(
    () => (canvasesQuery.data?.status === 200 ? canvasesQuery.data.data.items : []),
    [canvasesQuery.data],
  )
  const canvasMap = useMemo(() => new Map(canvases.map((c) => [c.id, c])), [canvases])

  const listQuery = useListAnalysisDashboards(scopeParams, {
    query: { queryKey: withTenantQueryKey(getListAnalysisDashboardsQueryKey(scopeParams), tenantId) },
  })
  const rawItems = useMemo(() => (listQuery.data?.status === 200 ? listQuery.data.data.items : []), [listQuery.data])
  const canCreate = listQuery.data?.status === 200 ? listQuery.data.data.can_create : false

  const filteredItems = useMemo(() => {
    const q = keyword.trim().toLowerCase()
    if (!q) {
      return rawItems
    }
    return rawItems.filter(
      (item) => item.name.toLowerCase().includes(q) || (item.description ?? '').toLowerCase().includes(q),
    )
  }, [keyword, rawItems])

  const effectiveSelectedId = useMemo(() => {
    if (selectedDashboardId && filteredItems.some((item) => item.id === selectedDashboardId)) {
      return selectedDashboardId
    }
    return filteredItems[0]?.id ?? null
  }, [filteredItems, selectedDashboardId])

  const detailQuery = useGetAnalysisDashboard(effectiveSelectedId ?? '', {
    query: {
      enabled: Boolean(effectiveSelectedId),
      queryKey: withTenantQueryKey(getGetAnalysisDashboardQueryKey(effectiveSelectedId ?? ''), tenantId),
    },
  })

  const activeDashboard: DashboardItem | null =
    detailQuery.data?.status === 200
      ? detailQuery.data.data
      : (filteredItems.find((item) => item.id === effectiveSelectedId) ?? null)

  const hasUnsavedDraft =
    draftEdits !== null &&
    activeDashboard !== null &&
    draftEdits.dashboardId === activeDashboard.id &&
    draftEdits.baseVersion === activeDashboard.version

  const displayedWidgets = useMemo<DashboardWidget[]>(() => {
    if (hasUnsavedDraft) {
      return draftEdits.widgets
    }
    return activeDashboard?.layout.widgets ?? []
  }, [activeDashboard?.layout.widgets, draftEdits, hasUnsavedDraft])

  const displayedGlobalFilters = useMemo<DashboardGlobalFilter[]>(() => {
    if (hasUnsavedDraft) {
      return draftEdits.globalFilters
    }
    return activeDashboard?.global_filters ?? []
  }, [activeDashboard?.global_filters, draftEdits, hasUnsavedDraft])

  const queryPayload = useMemo<DashboardDataQuery>(() => {
    const cleanFilters: Record<string, Scalar | null> = {}
    for (const [k, v] of Object.entries(appliedFilters)) {
      if (v !== null && v !== '') {
        cleanFilters[k] = v
      }
    }
    return {
      filter_values: cleanFilters,
      linkage_filters: linkage ? linkage.filters : {},
      source_widget_id: linkage ? linkage.sourceWidgetId : null,
      max_rows_per_widget: 500,
    }
  }, [appliedFilters, linkage])

  const canRunDashboard = activeDashboard?.can_run !== false
  const canInteractDashboard = activeDashboard?.can_interact !== false
  const canReshareDashboard = Boolean(activeDashboard?.can_reshare)

  const dashboardDataQuery = useQuery({
    enabled: Boolean(activeDashboard?.id) && canRunDashboard,
    queryKey: withTenantQueryKey(
      [
        '/api/v1/tenant/analysis/dashboards',
        activeDashboard?.id ?? '',
        'query',
        activeDashboard?.version ?? 0,
        queryPayload,
        refreshNonce,
      ] as const,
      tenantId,
    ),
    queryFn: ({ signal }) => queryAnalysisDashboardData(activeDashboard?.id ?? '', queryPayload, { signal }),
  })

  const liveData = dashboardDataQuery.data?.status === 200 ? dashboardDataQuery.data.data : null
  const widgetDataById = useMemo(() => {
    const map = new Map<string, DashboardWidgetData>()
    for (const item of liveData?.widgets ?? []) {
      map.set(item.widget_id, item)
    }
    return map
  }, [liveData?.widgets])

  const createMutation = useCreateAnalysisDashboard()
  const updateMutation = useUpdateAnalysisDashboard()
  const deleteMutation = useDeleteAnalysisDashboard()

  const invalidateDashboards = async (dashboardId?: string) => {
    await queryClient.invalidateQueries({ queryKey: ['/api/v1/tenant/analysis/dashboards'] })
    if (dashboardId) {
      await queryClient.invalidateQueries({ queryKey: getGetAnalysisDashboardQueryKey(dashboardId) })
    }
  }

  const selectDashboard = (item: DashboardItem) => {
    setSelectedDashboardId(item.id)
    setDraftEdits(null)
    const defaults = buildInitialFilterInputs(item.global_filters ?? [])
    setFilterInputs(defaults)
    setAppliedFilters(defaults)
    setLinkage(null)
  }

  const updateDraft = (
    updater: (prev: { widgets: DashboardWidget[]; globalFilters: DashboardGlobalFilter[] }) => {
      widgets: DashboardWidget[]
      globalFilters: DashboardGlobalFilter[]
    },
  ) => {
    if (!activeDashboard) {
      return
    }
    const base = hasUnsavedDraft
      ? { widgets: draftEdits.widgets, globalFilters: draftEdits.globalFilters }
      : {
          widgets: [...(activeDashboard.layout.widgets ?? [])],
          globalFilters: [...(activeDashboard.global_filters ?? [])],
        }
    const next = updater(base)
    setDraftEdits({
      dashboardId: activeDashboard.id,
      baseVersion: activeDashboard.version,
      widgets: next.widgets,
      globalFilters: next.globalFilters,
    })
  }

  const handleSaveLayout = () => {
    if (!activeDashboard || !hasUnsavedDraft) {
      return
    }
    setFeedback(null)
    updateMutation.mutate(
      {
        dashboardId: activeDashboard.id,
        data: {
          version: activeDashboard.version,
          layout: {
            columns: activeDashboard.layout.columns ?? 12,
            widgets: draftEdits.widgets,
          },
          global_filters: draftEdits.globalFilters,
        },
      },
      {
        onSuccess: (res) => {
          if (res.status === 200) {
            setDraftEdits(null)
            setLinkage(null)
            setFeedback({ tone: 'success', message: `已保存仪表盘布局（v${String(res.data.version)}）并刷新数据` })
            void invalidateDashboards(activeDashboard.id)
          }
        },
        onError: (err) => {
          setFeedback({ tone: 'danger', message: formatDeliverableError(err, '保存仪表盘布局失败') })
        },
      },
    )
  }

  const handleCreateDashboard = (payload: DashboardCreate) => {
    setFeedback(null)
    createMutation.mutate(
      { data: payload },
      {
        onSuccess: (res) => {
          if (res.status === 200) {
            setMetaModal(null)
            setSelectedDashboardId(res.data.id)
            setDraftEdits(null)
            setFilterInputs({})
            setAppliedFilters({})
            setLinkage(null)
            setFeedback({ tone: 'success', message: '已创建多画布仪表盘，请添加数据组件' })
            void invalidateDashboards(res.data.id)
          }
        },
      },
    )
  }

  const handleEditDashboardMeta = (dashboardId: string, payload: DashboardUpdate) => {
    setFeedback(null)
    updateMutation.mutate(
      { dashboardId, data: payload },
      {
        onSuccess: (res) => {
          if (res.status === 200) {
            setMetaModal(null)
            setFeedback({ tone: 'success', message: '已更新仪表盘基本信息' })
            void invalidateDashboards(dashboardId)
          }
        },
      },
    )
  }

  const handleConfirmDelete = () => {
    if (!deleteTarget) {
      return
    }
    setFeedback(null)
    deleteMutation.mutate(
      { dashboardId: deleteTarget.id, params: { version: deleteTarget.version } },
      {
        onSuccess: () => {
          const removedId = deleteTarget.id
          setDeleteTarget(null)
          setDraftEdits(null)
          setLinkage(null)
          if (selectedDashboardId === removedId) {
            setSelectedDashboardId(null)
          }
          setFeedback({ tone: 'success', message: `已删除仪表盘「${deleteTarget.name}」` })
          void invalidateDashboards(removedId)
        },
      },
    )
  }

  const handleMoveWidget = (index: number, delta: -1 | 1) => {
    const target = index + delta
    if (target < 0 || target >= displayedWidgets.length) {
      return
    }
    updateDraft((prev) => {
      const nextWidgets = [...prev.widgets]
      const current = nextWidgets[index]
      const swap = nextWidgets[target]
      if (!current || !swap) {
        return prev
      }
      nextWidgets[index] = swap
      nextWidgets[target] = current
      return { ...prev, widgets: nextWidgets }
    })
  }

  const handleCycleWidth = (widgetId: string) => {
    updateDraft((prev) => ({
      ...prev,
      widgets: prev.widgets.map((w) =>
        w.widget_id === widgetId
          ? {
              ...w,
              position: {
                x: w.position?.x ?? 0,
                y: w.position?.y ?? 0,
                h: w.position?.h ?? 4,
                w: cycleWidgetWidth(w.position?.w),
              },
            }
          : w,
      ),
    }))
  }

  const handleRemoveWidget = (widgetId: string) => {
    updateDraft((prev) => ({
      ...prev,
      widgets: prev.widgets.filter((w) => w.widget_id !== widgetId),
    }))
  }

  const handleTriggerLinkage = (sourceWidget: DashboardWidget, nextFilters: Record<string, Scalar | Scalar[]>) => {
    const entries = Object.entries(nextFilters)
    if (entries.length === 0) {
      return
    }
    // 再次点击相同联动项则切换取消联动
    const isSame =
      linkage !== null &&
      linkage.sourceWidgetId === sourceWidget.widget_id &&
      entries.every(([k, v]) => areLinkageValuesEqual(linkage.filters[k], v)) &&
      Object.keys(linkage.filters).length === entries.length
    if (isSame) {
      setLinkage(null)
      return
    }
    setLinkage({
      sourceWidgetId: sourceWidget.widget_id,
      sourceWidgetTitle: sourceWidget.title,
      filters: nextFilters,
    })
  }

  const hasOpenOverlay = Boolean(
    metaModal ||
    widgetModal ||
    filtersModalOpen ||
    aiProposeModalOpen ||
    reviewDrawerOpen ||
    internalShareModalOpen ||
    shareModalOpen ||
    deleteTarget,
  )

  // 全屏演示模式：对壳层背景节点置 inert 防止 Tab 逃逸，并按弹层优先顺序响应 Esc
  useEffect(() => {
    if (!isPresentationMode) return
    const rootEl = presentationRootRef.current
    const markedInert: HTMLElement[] = []
    if (rootEl && typeof document !== 'undefined') {
      let cur: HTMLElement | null = rootEl
      while (cur.parentElement && cur.parentElement !== document.body) {
        const parentEl: HTMLElement = cur.parentElement
        for (const sibling of Array.from(parentEl.children)) {
          if (sibling !== cur && sibling instanceof HTMLElement && !sibling.inert) {
            sibling.inert = true
            markedInert.push(sibling)
          }
        }
        cur = parentEl
      }
    }
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape' && !hasOpenOverlay) {
        event.preventDefault()
        setIsPresentationMode(false)
      }
    }
    window.addEventListener('keydown', onKeyDown)
    return () => {
      window.removeEventListener('keydown', onKeyDown)
      for (const el of markedInert) {
        el.inert = false
      }
    }
  }, [hasOpenOverlay, isPresentationMode])

  const startPointerLayout = (
    event: ReactPointerEvent<HTMLElement>,
    widget: DashboardWidget,
    mode: 'drag' | 'resize',
  ) => {
    if (!activeDashboard?.can_edit || isPresentationMode) return
    if (event.button !== 0) return
    event.preventDefault()
    const gridWidth = gridRef.current?.getBoundingClientRect().width ?? 960
    const colWidthPx = Math.max(40, gridWidth / DASHBOARD_GRID_COLUMNS)
    const pos = clampWidgetPosition(widget.position)
    pointerSessionRef.current = {
      mode,
      widgetId: widget.widget_id,
      pointerId: event.pointerId,
      startClientX: event.clientX,
      startClientY: event.clientY,
      colWidthPx,
      rowHeightPx: 76,
      originX: pos.x ?? 0,
      originY: pos.y ?? 0,
      originW: pos.w ?? 6,
      originH: pos.h ?? 4,
      baseWidgets: displayedWidgets,
    }
    setActivePointerWidgetId(widget.widget_id)
    if (typeof event.currentTarget.setPointerCapture === 'function') {
      try {
        event.currentTarget.setPointerCapture(event.pointerId)
      } catch {
        // 某些无头测试合成指针事件可能不支持 pointerCapture，忽略即可
      }
    }
  }

  const handlePointerLayoutMove = (event: ReactPointerEvent<HTMLElement>) => {
    const session = pointerSessionRef.current
    if (!session || session.pointerId !== event.pointerId) return
    const deltaCols = Math.round((event.clientX - session.startClientX) / session.colWidthPx)
    const deltaRows = Math.round((event.clientY - session.startClientY) / session.rowHeightPx)
    if (session.mode === 'drag') {
      const nextX = session.originX + deltaCols
      const nextY = session.originY + deltaRows
      const nextWidgets = moveWidgetToGrid(session.baseWidgets, session.widgetId, nextX, nextY)
      updateDraft((prev) => ({ ...prev, widgets: nextWidgets }))
    } else {
      const nextW = session.originW + deltaCols
      const nextH = session.originH + deltaRows
      const nextWidgets = resizeWidgetToGrid(session.baseWidgets, session.widgetId, nextW, nextH)
      updateDraft((prev) => ({ ...prev, widgets: nextWidgets }))
    }
  }

  const finishPointerLayout = (event: ReactPointerEvent<HTMLElement>) => {
    const session = pointerSessionRef.current
    if (!session || session.pointerId !== event.pointerId) return
    pointerSessionRef.current = null
    setActivePointerWidgetId(null)
    if (typeof event.currentTarget.releasePointerCapture === 'function') {
      try {
        event.currentTarget.releasePointerCapture(event.pointerId)
      } catch {
        // ignore
      }
    }
  }

  const handleWidgetKeyboardLayout = (event: ReactKeyboardEvent<HTMLElement>, widget: DashboardWidget) => {
    if (!activeDashboard?.can_edit || isPresentationMode) return
    if (
      event.key !== 'ArrowLeft' &&
      event.key !== 'ArrowRight' &&
      event.key !== 'ArrowUp' &&
      event.key !== 'ArrowDown'
    ) {
      return
    }
    event.preventDefault()
    const result = nudgeWidgetWithKeyboard(displayedWidgets, widget.widget_id, event.key, event.shiftKey)
    if (!result) return
    updateDraft((prev) => ({ ...prev, widgets: result.widgets }))
    setLayoutAnnouncement(result.announcement)
  }

  const handleAutoPackLayout = () => {
    updateDraft((prev) => ({
      ...prev,
      widgets: autoPackDashboardWidgets(prev.widgets),
    }))
    setLayoutAnnouncement('已按 12 列紧凑网格自动整理全部组件布局')
  }

  const handleConfirmCreateAiDashboard = (proposal: DashboardProposalResponse, projectId: string | null) => {
    setFeedback(null)
    createMutation.mutate(
      {
        data: {
          name: proposal.suggested_name,
          description: proposal.suggested_description ?? null,
          project_id: projectId,
          layout: proposal.layout,
          global_filters: proposal.global_filters ?? [],
        },
      },
      {
        onSuccess: (res) => {
          if (res.status === 200) {
            setAiProposeModalOpen(false)
            setSelectedDashboardId(res.data.id)
            setDraftEdits(null)
            const defaults = buildInitialFilterInputs(proposal.global_filters ?? [])
            setFilterInputs(defaults)
            setAppliedFilters(defaults)
            setLinkage(null)
            setFeedback({ tone: 'success', message: `已按 AI 建议创建仪表盘「${proposal.suggested_name}」` })
            void invalidateDashboards(res.data.id)
          }
        },
        onError: (err) => {
          setFeedback({ tone: 'danger', message: formatDeliverableError(err, '创建 AI 建议仪表盘失败') })
        },
      },
    )
  }

  const handleApplyAiProposalToDraft = (proposal: DashboardProposalResponse) => {
    updateDraft(() => ({
      widgets: proposal.layout.widgets ?? [],
      globalFilters: proposal.global_filters ?? [],
    }))
    setAiProposeModalOpen(false)
    setFeedback({ tone: 'success', message: '已将 AI 建议布局应用至当前草稿，请核对后点击「保存布局」生效' })
  }

  const metaModalError =
    metaModal?.mode === 'create'
      ? createMutation.error
        ? formatDeliverableError(createMutation.error, '新建仪表盘失败')
        : null
      : updateMutation.error
        ? formatDeliverableError(updateMutation.error, '更新仪表盘信息失败')
        : null

  return (
    <div className="flex min-w-0 flex-col gap-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="min-w-0">
          <h1 className="text-base font-semibold text-foreground">多画布仪表盘</h1>
          <p className="text-xs text-muted">
            跨多张分析画布编排指标卡、明细表与统计图表，支持全局筛选、组件联动过滤与逐组件实时权限隔离。
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2 text-xs text-muted tabular-nums">
          <span>可见仪表盘 {formatNumber(rawItems.length)} 个</span>
          {canCreate || activeDashboard?.can_edit ? (
            <Button
              type="button"
              size="sm"
              variant="outline"
              data-testid="open-ai-dashboard-propose-btn"
              onPress={() => {
                setAiProposeModalOpen(true)
              }}
            >
              <Sparkles className="size-3.5" aria-hidden="true" />
              <span>AI 建议看板</span>
            </Button>
          ) : null}
        </div>
      </div>

      {feedback ? (
        <Alert status={feedback.tone === 'success' ? 'success' : 'danger'}>
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Title>{feedback.message}</Alert.Title>
          </Alert.Content>
        </Alert>
      ) : null}

      <ScopeFilterBar
        scope={scope}
        onScopeChange={(next) => {
          setScope(next)
          setSelectedDashboardId(null)
          setDraftEdits(null)
          setLinkage(null)
        }}
        scopeOptions={scopeOptions}
        keyword={keyword}
        onKeywordChange={setKeyword}
        searchPlaceholder="搜索仪表盘名称或说明…"
        onRefresh={() => {
          void listQuery.refetch()
          if (effectiveSelectedId) {
            void detailQuery.refetch()
            setRefreshNonce((n) => n + 1)
          }
        }}
        isRefreshing={listQuery.isFetching || dashboardDataQuery.isFetching}
        createLabel="新建仪表盘"
        canCreate={canCreate}
        onCreate={() => {
          createMutation.reset()
          setMetaModal({ mode: 'create', target: null })
        }}
      />

      {listQuery.isError ? (
        <Alert status="danger">
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Title>{formatDeliverableError(listQuery.error, '加载仪表盘列表失败')}</Alert.Title>
          </Alert.Content>
        </Alert>
      ) : null}

      <div className="grid min-w-0 grid-cols-1 gap-3 xl:grid-cols-[288px_minmax(0,1fr)]">
        {/* 左侧仪表盘列表 */}
        <Card className="flex min-w-0 flex-col gap-2 rounded-lg border border-separator bg-surface p-3">
          <div className="flex items-center justify-between border-b border-separator pb-2">
            <span className="text-xs font-semibold text-foreground">仪表盘清单</span>
            <span className="text-xs text-muted tabular-nums">共 {formatNumber(filteredItems.length)} 个</span>
          </div>

          {listQuery.isPending ? (
            <div className="flex flex-col gap-2">
              <Skeleton className="h-16 w-full rounded-md" />
              <Skeleton className="h-16 w-full rounded-md" />
            </div>
          ) : filteredItems.length === 0 ? (
            <div className="flex flex-col items-center gap-2 rounded-md border border-dashed border-separator bg-surface-secondary px-4 py-8 text-center">
              <LayoutDashboard className="size-6 text-muted" aria-hidden="true" />
              <p className="text-sm font-medium text-foreground">暂无可见仪表盘</p>
              <p className="text-xs text-muted">点击「新建仪表盘」编排您的首个多画布交互看板。</p>
            </div>
          ) : (
            <div className="flex flex-col gap-1.5" role="listbox" aria-label="多画布仪表盘列表">
              {filteredItems.map((item) => {
                const isSelected = item.id === effectiveSelectedId
                return (
                  <button
                    key={item.id}
                    type="button"
                    role="option"
                    aria-selected={isSelected}
                    onClick={() => {
                      selectDashboard(item)
                    }}
                    className={`flex w-full flex-col gap-1.5 rounded-md border p-2.5 text-left transition-colors focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent motion-reduce:transition-none ${
                      isSelected
                        ? 'border-accent-border bg-accent-soft text-accent-soft-foreground'
                        : 'border-separator bg-surface text-foreground hover:bg-surface-secondary'
                    }`}
                  >
                    <div className="flex min-w-0 items-center justify-between gap-2">
                      <span className="truncate text-sm font-medium text-foreground" title={item.name}>
                        {item.name}
                      </span>
                      <span className="shrink-0 rounded-sm border border-separator bg-surface px-1.5 py-0.5 font-mono text-[11px] text-foreground tabular-nums">
                        v{item.version}
                      </span>
                    </div>
                    <div className="flex flex-wrap items-center gap-1.5 text-[11px] text-muted tabular-nums">
                      <ProChip tone="default">{resolveScopeLabel(item.project_id, projectMap)}</ProChip>
                      <span>{formatNumber(item.layout.widgets?.length ?? 0)} 组件</span>
                      <span>· {formatNumber(item.canvas_ids?.length ?? 0)} 画布</span>
                    </div>
                    <div className="text-[11px] text-muted tabular-nums">
                      更新于 {formatDateTimeMinute(item.updated_at)}
                    </div>
                  </button>
                )
              })}
            </div>
          )}
        </Card>

        {/* 右侧仪表盘实时看板与设计器（支持全屏演示模式） */}
        <div
          ref={presentationRootRef}
          data-testid={isPresentationMode ? 'dashboard-presentation-fullscreen' : 'dashboard-workspace-panel'}
          className={
            isPresentationMode
              ? 'fixed inset-0 z-40 flex min-w-0 flex-col gap-3 overflow-y-auto bg-background p-4 sm:p-6'
              : 'flex min-w-0 flex-col gap-3'
          }
        >
          <span role="status" aria-live="polite" className="sr-only">
            {layoutAnnouncement}
          </span>
          {!activeDashboard ? (
            <Card className="flex min-h-[260px] flex-col items-center justify-center gap-2 rounded-lg border border-separator bg-surface p-8 text-center">
              <LayoutDashboard className="size-8 text-muted" aria-hidden="true" />
              <p className="text-sm font-medium text-foreground">请选择左侧仪表盘开始查看或编排</p>
              <p className="text-xs text-muted">每个组件均实时按当前用户权限独立计算，支持跨画布联动与溯源。</p>
            </Card>
          ) : (
            <>
              {/* 看板工具头 */}
              <Card className="flex flex-col gap-3 rounded-lg border border-separator bg-surface p-4">
                <div className="flex flex-wrap items-start justify-between gap-3">
                  <div className="flex min-w-0 flex-col gap-1">
                    <div className="flex flex-wrap items-center gap-2">
                      <h2 className="text-base font-semibold text-foreground">{activeDashboard.name}</h2>
                      <ProChip tone="accent">v{activeDashboard.version}</ProChip>
                      <ProChip tone="default">{resolveScopeLabel(activeDashboard.project_id, projectMap)}</ProChip>
                      {hasUnsavedDraft ? <ProChip tone="warning">布局有未保存改动</ProChip> : null}
                    </div>
                    {activeDashboard.description ? (
                      <p className="text-xs text-muted">{activeDashboard.description}</p>
                    ) : null}
                    {liveData?.executed_at ? (
                      <span className="text-[11px] text-muted tabular-nums">
                        最近实时计算：{formatDateTimeMinute(liveData.executed_at)}
                      </span>
                    ) : null}
                  </div>

                  <div className="flex shrink-0 flex-wrap items-center gap-1.5">
                    <Button
                      type="button"
                      size="sm"
                      variant={isPresentationMode ? 'primary' : 'outline'}
                      data-testid="dashboard-fullscreen-btn"
                      aria-pressed={isPresentationMode}
                      onPress={() => {
                        setIsPresentationMode((prev) => !prev)
                      }}
                    >
                      {isPresentationMode ? (
                        <Minimize2 className="size-3.5" aria-hidden="true" />
                      ) : (
                        <Maximize2 className="size-3.5" aria-hidden="true" />
                      )}
                      <span>{isPresentationMode ? '退出全屏演示' : '全屏演示'}</span>
                    </Button>
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      isPending={dashboardDataQuery.isFetching}
                      isDisabled={!canRunDashboard}
                      onPress={() => {
                        setRefreshNonce((n) => n + 1)
                      }}
                    >
                      <RefreshCw className="size-3.5" aria-hidden="true" />
                      <span>刷新数据</span>
                    </Button>
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      data-testid="open-dashboard-review-btn"
                      onPress={() => {
                        setReviewDrawerOpen(true)
                      }}
                    >
                      <ClipboardCheck className="size-3.5" aria-hidden="true" />
                      <span>成果审核</span>
                    </Button>
                    {canReshareDashboard ? (
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        data-testid="open-dashboard-internal-share-btn"
                        onPress={() => {
                          setInternalShareModalOpen(true)
                        }}
                      >
                        <Users className="size-3.5" aria-hidden="true" />
                        <span>内部分享</span>
                      </Button>
                    ) : null}
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      isDisabled={activeDashboard.can_reshare === false}
                      data-testid="open-dashboard-share-btn"
                      onPress={() => {
                        setShareModalOpen(true)
                      }}
                    >
                      <Share2 className="size-3.5" aria-hidden="true" />
                      <span>外部分享</span>
                    </Button>
                    {activeDashboard.can_edit && !isPresentationMode ? (
                      <>
                        <Button
                          type="button"
                          size="sm"
                          variant="outline"
                          data-testid="dashboard-autopack-btn"
                          isDisabled={displayedWidgets.length === 0}
                          onPress={handleAutoPackLayout}
                        >
                          <LayoutGrid className="size-3.5" aria-hidden="true" />
                          <span>自动整理排版</span>
                        </Button>
                        <Button
                          type="button"
                          size="sm"
                          variant="outline"
                          onPress={() => {
                            setWidgetModal({ editing: null })
                          }}
                        >
                          <Plus className="size-3.5" aria-hidden="true" />
                          <span>添加组件</span>
                        </Button>
                        <Button
                          type="button"
                          size="sm"
                          variant="outline"
                          onPress={() => {
                            setFiltersModalOpen(true)
                          }}
                        >
                          <SlidersHorizontal className="size-3.5" aria-hidden="true" />
                          <span>全局筛选器</span>
                        </Button>
                        <Button
                          type="button"
                          size="sm"
                          variant="outline"
                          onPress={() => {
                            updateMutation.reset()
                            setMetaModal({ mode: 'edit', target: activeDashboard })
                          }}
                        >
                          <Pencil className="size-3.5" aria-hidden="true" />
                          <span>编辑信息</span>
                        </Button>
                        {hasUnsavedDraft ? (
                          <>
                            <Button
                              type="button"
                              size="sm"
                              variant="primary"
                              isPending={updateMutation.isPending}
                              onPress={handleSaveLayout}
                            >
                              <Save className="size-3.5" aria-hidden="true" />
                              <span>保存布局</span>
                            </Button>
                            <Button
                              type="button"
                              size="sm"
                              variant="ghost"
                              isDisabled={updateMutation.isPending}
                              onPress={() => {
                                setDraftEdits(null)
                              }}
                            >
                              还原
                            </Button>
                          </>
                        ) : null}
                        <Button
                          type="button"
                          size="sm"
                          variant="outline"
                          className="text-danger"
                          onPress={() => {
                            deleteMutation.reset()
                            setDeleteTarget(activeDashboard)
                          }}
                        >
                          <Trash2 className="size-3.5" aria-hidden="true" />
                          <span>删除</span>
                        </Button>
                      </>
                    ) : null}
                  </div>
                </div>

                {/* 运行期全局筛选栏 */}
                {displayedGlobalFilters.length > 0 ? (
                  <div className="flex flex-wrap items-end gap-2.5 border-t border-separator pt-3">
                    <div className="flex items-center gap-1.5 self-center text-xs font-medium text-muted">
                      <Filter className="size-3.5" aria-hidden="true" />
                      <span>全局筛选：</span>
                    </div>
                    {displayedGlobalFilters.map((flt) => {
                      const rawVal = filterInputs[flt.filter_id]
                      if (flt.kind === DashboardGlobalFilterKind.number) {
                        const numVal = typeof rawVal === 'number' ? rawVal : null
                        return (
                          <div key={flt.filter_id} className="w-44">
                            <ProNumberInput
                              label={flt.label}
                              size="sm"
                              value={numVal}
                              placeholder="输入数值"
                              onChange={(val) => {
                                setFilterInputs((prev) => ({ ...prev, [flt.filter_id]: val }))
                              }}
                            />
                          </div>
                        )
                      }
                      return (
                        <div key={flt.filter_id} className="w-48">
                          <TextField
                            value={rawVal === null || rawVal === undefined ? '' : String(rawVal)}
                            onChange={(val) => {
                              setFilterInputs((prev) => ({ ...prev, [flt.filter_id]: val || null }))
                            }}
                          >
                            <Label className="text-xs font-medium text-foreground">{flt.label}</Label>
                            <Input placeholder={`筛选${flt.label}…`} />
                          </TextField>
                        </div>
                      )
                    })}
                    <div className="flex items-center gap-1.5">
                      <Button
                        type="button"
                        size="sm"
                        variant="primary"
                        isPending={dashboardDataQuery.isFetching}
                        isDisabled={!canRunDashboard || !canInteractDashboard}
                        onPress={() => {
                          setAppliedFilters({ ...filterInputs })
                        }}
                      >
                        应用筛选
                      </Button>
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        isDisabled={!canInteractDashboard}
                        onPress={() => {
                          const defaults = buildInitialFilterInputs(displayedGlobalFilters)
                          setFilterInputs(defaults)
                          setAppliedFilters(defaults)
                        }}
                      >
                        重置筛选
                      </Button>
                    </div>
                  </div>
                ) : null}

                {/* 组件点击联动状态条 */}
                {linkage ? (
                  <div
                    role="status"
                    data-testid="dashboard-linkage-bar"
                    className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-accent-border bg-accent-soft px-3 py-2 text-xs text-accent-soft-foreground"
                  >
                    <div className="flex flex-wrap items-center gap-2">
                      <Link2 className="size-3.5 shrink-0" aria-hidden="true" />
                      <span>
                        已启用组件联动（来源：<strong>{linkage.sourceWidgetTitle}</strong>）：
                      </span>
                      {Object.entries(linkage.filters).map(([k, v]) => (
                        <ProChip key={k} tone="accent">
                          {formatLinkageFilterDisplay(k, v)}
                        </ProChip>
                      ))}
                    </div>
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      onPress={() => {
                        setLinkage(null)
                      }}
                    >
                      <X className="size-3.5" aria-hidden="true" />
                      <span>一键清除联动</span>
                    </Button>
                  </div>
                ) : null}

                {dashboardDataQuery.isError ? (
                  <Alert status="danger">
                    <Alert.Indicator />
                    <Alert.Content>
                      <Alert.Title>
                        {formatDeliverableError(dashboardDataQuery.error, '仪表盘实时计算失败，请稍后重试')}
                      </Alert.Title>
                    </Alert.Content>
                  </Alert>
                ) : null}
              </Card>

              {/* 多画布卡片编排网格 */}
              {displayedWidgets.length === 0 ? (
                <Card className="flex flex-col items-center justify-center gap-2 rounded-lg border border-dashed border-separator bg-surface p-10 text-center">
                  <LayoutDashboard className="size-7 text-muted" aria-hidden="true" />
                  <p className="text-sm font-medium text-foreground">该仪表盘尚未添加组件卡片</p>
                  <p className="text-xs text-muted">
                    点击「添加组件」，绑定任意可见已保存画布的节点输出，支持 KPI、表格、7 类统计图表与说明文本。
                  </p>
                  {activeDashboard.can_edit ? (
                    <Button
                      type="button"
                      size="sm"
                      variant="primary"
                      className="mt-1"
                      onPress={() => {
                        setWidgetModal({ editing: null })
                      }}
                    >
                      <Plus className="size-3.5" aria-hidden="true" />
                      <span>添加首个组件</span>
                    </Button>
                  ) : null}
                </Card>
              ) : (
                <div
                  ref={gridRef}
                  data-testid="dashboard-freeform-grid"
                  className="grid min-w-0 grid-cols-12 gap-3 lg:auto-rows-[minmax(68px,auto)]"
                >
                  {displayedWidgets.map((widget, index) => {
                    const liveWidget = widgetDataById.get(widget.widget_id)
                    const visualType = resolveVisualTypeFromWidget(widget)
                    const clampedPos = clampWidgetPosition(widget.position)
                    const colSpanClass = getGridColSpanClass(clampedPos.w)
                    const linkedCanvas = widget.canvas_id ? canvasMap.get(widget.canvas_id) : undefined
                    const effectiveLinkageKeys = liveWidget?.linkage_keys ?? widget.linkage_keys ?? []
                    const widgetGridStyle = {
                      '--dash-col-start': String((clampedPos.x ?? 0) + 1),
                      '--dash-col-span': String(clampedPos.w ?? 6),
                      '--dash-row-start': String((clampedPos.y ?? 0) + 1),
                      '--dash-row-span': String(clampedPos.h ?? 4),
                    } as CSSProperties

                    // 提取可供点击联动的维值快捷入口（辅助图表鼠标点击与键盘无障碍操作）
                    const quickLinkageOptions: Array<{ key: string; value: Scalar }> = []
                    if (
                      liveWidget?.status === 'ok' &&
                      !liveWidget.suppressed &&
                      effectiveLinkageKeys.length > 0 &&
                      widget.widget_type !== DashboardWidgetWidgetType.table &&
                      liveWidget.rows?.length
                    ) {
                      const primaryKey =
                        effectiveLinkageKeys.find(
                          (k) => liveWidget.columns && Object.prototype.hasOwnProperty.call(liveWidget.columns, k),
                        ) ?? effectiveLinkageKeys[0]
                      if (primaryKey) {
                        const seen = new Set<string>()
                        for (const row of liveWidget.rows) {
                          const rawVal = row[primaryKey]
                          if (rawVal === null || rawVal === undefined || rawVal === '') continue
                          const strKey = String(rawVal)
                          if (!seen.has(strKey)) {
                            seen.add(strKey)
                            quickLinkageOptions.push({ key: primaryKey, value: rawVal })
                            if (quickLinkageOptions.length >= 6) break
                          }
                        }
                      }
                    }

                    return (
                      <Card
                        key={widget.widget_id}
                        data-testid={`dashboard-widget-${widget.widget_id}`}
                        data-grid-x={clampedPos.x ?? 0}
                        data-grid-y={clampedPos.y ?? 0}
                        data-grid-w={clampedPos.w ?? 6}
                        data-grid-h={clampedPos.h ?? 4}
                        style={widgetGridStyle}
                        className={`relative flex min-w-0 flex-col gap-2.5 rounded-lg border bg-surface p-3.5 ${colSpanClass} lg:[grid-column:var(--dash-col-start)/span_var(--dash-col-span)] lg:[grid-row:var(--dash-row-start)/span_var(--dash-row-span)] ${
                          activePointerWidgetId === widget.widget_id
                            ? 'border-accent ring-2 ring-accent/40'
                            : 'border-separator'
                        }`}
                      >
                        <div className="flex min-w-0 flex-wrap items-start justify-between gap-2 border-b border-separator pb-2">
                          <div className="flex min-w-0 items-start gap-1.5">
                            {activeDashboard.can_edit && !isPresentationMode ? (
                              <button
                                type="button"
                                data-testid={`dashboard-drag-handle-${widget.widget_id}`}
                                aria-label={`拖拽或使用方向键移动组件 ${widget.title}（Shift+方向键缩放尺寸）`}
                                title="按住拖拽移动；聚焦后方向键移动，Shift+方向键调整宽高"
                                onPointerDown={(event) => {
                                  startPointerLayout(event, widget, 'drag')
                                }}
                                onPointerMove={handlePointerLayoutMove}
                                onPointerUp={finishPointerLayout}
                                onPointerCancel={finishPointerLayout}
                                onKeyDown={(event) => {
                                  handleWidgetKeyboardLayout(event, widget)
                                }}
                                className="mt-0.5 flex size-6 shrink-0 cursor-grab items-center justify-center rounded-sm text-muted hover:bg-surface-secondary hover:text-foreground focus-visible:outline-2 focus-visible:outline-accent active:cursor-grabbing"
                              >
                                <GripVertical className="size-3.5" aria-hidden="true" />
                              </button>
                            ) : null}
                            <div className="flex min-w-0 flex-col gap-0.5">
                              <div className="flex min-w-0 flex-wrap items-center gap-1.5">
                                <h3 className="truncate text-sm font-semibold text-foreground" title={widget.title}>
                                  {widget.title}
                                </h3>
                                <ProChip tone="default">{DASHBOARD_CARD_VISUAL_LABELS[visualType]}</ProChip>
                                {effectiveLinkageKeys.length > 0 ? (
                                  <ProChip tone="accent">联动：{effectiveLinkageKeys.join(' / ')}</ProChip>
                                ) : null}
                              </div>
                              {widget.canvas_id ? (
                                <span className="truncate text-[11px] text-muted tabular-nums">
                                  来源：{linkedCanvas?.name ?? '关联画布'}
                                  {liveWidget?.canvas_version ? ` v${String(liveWidget.canvas_version)}` : ''}
                                  {widget.node_id ? ` · ${widget.node_id}` : ''}
                                </span>
                              ) : null}
                            </div>
                          </div>

                          <div className="flex shrink-0 flex-wrap items-center gap-1">
                            {widget.canvas_id && onOpenCanvas ? (
                              <Button
                                type="button"
                                size="sm"
                                variant="ghost"
                                className="h-6 px-1.5 text-xs text-link"
                                onPress={() => {
                                  if (widget.canvas_id) {
                                    onOpenCanvas(widget.canvas_id)
                                  }
                                }}
                              >
                                <span>查看来源画布</span>
                                <ExternalLink className="size-3" aria-hidden="true" />
                              </Button>
                            ) : null}

                            {activeDashboard.can_edit && !isPresentationMode ? (
                              <>
                                <Button
                                  type="button"
                                  isIconOnly
                                  size="sm"
                                  variant="ghost"
                                  aria-label={`前移组件 ${widget.title}`}
                                  isDisabled={index === 0}
                                  className="size-6 min-w-6"
                                  onPress={() => {
                                    handleMoveWidget(index, -1)
                                  }}
                                >
                                  <ArrowLeft className="size-3.5" aria-hidden="true" />
                                </Button>
                                <Button
                                  type="button"
                                  isIconOnly
                                  size="sm"
                                  variant="ghost"
                                  aria-label={`后移组件 ${widget.title}`}
                                  isDisabled={index === displayedWidgets.length - 1}
                                  className="size-6 min-w-6"
                                  onPress={() => {
                                    handleMoveWidget(index, 1)
                                  }}
                                >
                                  <ArrowRight className="size-3.5" aria-hidden="true" />
                                </Button>
                                <Button
                                  type="button"
                                  isIconOnly
                                  size="sm"
                                  variant="ghost"
                                  aria-label={`切换组件 ${widget.title} 宽度`}
                                  className="size-6 min-w-6"
                                  onPress={() => {
                                    handleCycleWidth(widget.widget_id)
                                  }}
                                >
                                  <Columns2 className="size-3.5" aria-hidden="true" />
                                </Button>
                                <Button
                                  type="button"
                                  isIconOnly
                                  size="sm"
                                  variant="ghost"
                                  aria-label={`编辑组件 ${widget.title}`}
                                  className="size-6 min-w-6"
                                  onPress={() => {
                                    setWidgetModal({ editing: widget })
                                  }}
                                >
                                  <Pencil className="size-3.5" aria-hidden="true" />
                                </Button>
                                <Button
                                  type="button"
                                  isIconOnly
                                  size="sm"
                                  variant="ghost"
                                  aria-label={`移除组件 ${widget.title}`}
                                  className="size-6 min-w-6 text-danger"
                                  onPress={() => {
                                    handleRemoveWidget(widget.widget_id)
                                  }}
                                >
                                  <Trash2 className="size-3.5" aria-hidden="true" />
                                </Button>
                              </>
                            ) : null}
                          </div>
                        </div>

                        {/* 组件主体渲染：严格区分 denied / suppressed / error / loading / ok */}
                        <div className="flex min-h-[140px] min-w-0 flex-1 flex-col justify-center">
                          {dashboardDataQuery.isPending && !liveWidget ? (
                            <Skeleton className="h-36 w-full rounded-md" />
                          ) : liveWidget?.status === 'denied' ? (
                            <div
                              role="status"
                              data-testid={`widget-denied-${widget.widget_id}`}
                              className="flex flex-col items-center justify-center gap-2 rounded-md border border-separator bg-surface-secondary px-4 py-8 text-center"
                            >
                              <span
                                aria-hidden="true"
                                className="flex size-9 items-center justify-center rounded-md border border-separator bg-surface text-muted"
                              >
                                <Lock className="size-4" />
                              </span>
                              <p className="text-sm font-medium text-foreground">无权查看该组件数据</p>
                              <p className="max-w-sm text-xs leading-relaxed text-muted">
                                当前账号对来源画布或底层数据集缺少访问授权，系统已按最小权限原则隔离此卡片（零数据展示）。
                              </p>
                            </div>
                          ) : liveWidget?.suppressed || liveWidget?.status === 'suppressed' ? (
                            <div
                              role="status"
                              data-testid={`widget-suppressed-${widget.widget_id}`}
                              className="flex flex-col items-center justify-center gap-2 rounded-md border border-warning-border bg-warning-soft px-4 py-8 text-center"
                            >
                              <span
                                aria-hidden="true"
                                className="flex size-9 items-center justify-center rounded-md border border-warning-border bg-surface text-warning-soft-foreground"
                              >
                                <ShieldAlert className="size-4" />
                              </span>
                              <p className="text-sm font-medium text-warning-soft-foreground">已触发小样本保护</p>
                              <p className="max-w-sm text-xs leading-relaxed text-warning-soft-foreground">
                                为防止反推涉人明细，符合最小样本阈值的分组及指标已按安全规范隐藏。
                              </p>
                            </div>
                          ) : liveWidget?.status === 'error' ? (
                            <div
                              role="alert"
                              className="flex flex-col items-center justify-center gap-2 rounded-md border border-danger-border bg-danger-soft px-4 py-6 text-center text-xs text-danger-soft-foreground"
                            >
                              <p className="font-medium">组件计算异常，请检查来源画布与节点配置</p>
                              <Button
                                type="button"
                                size="sm"
                                variant="outline"
                                onPress={() => {
                                  setRefreshNonce((n) => n + 1)
                                }}
                              >
                                重试计算
                              </Button>
                            </div>
                          ) : widget.widget_type === DashboardWidgetWidgetType.text ? (
                            <div className="rounded-md bg-surface-secondary p-3 text-sm leading-relaxed whitespace-pre-wrap text-foreground">
                              {liveWidget?.text_content ?? widget.text_content ?? '暂无文本说明'}
                            </div>
                          ) : !liveWidget ? (
                            <div
                              role="status"
                              className="flex flex-col items-center justify-center gap-1 rounded-md border border-dashed border-separator bg-surface-secondary px-4 py-6 text-center text-xs text-muted"
                            >
                              <span>新增组件尚未保存到后端，请点击「保存布局」后实时取数。</span>
                            </div>
                          ) : widget.widget_type === DashboardWidgetWidgetType.metric ? (
                            (() => {
                              const metric = extractMetricDisplay({
                                title: widget.title,
                                rows: liveWidget.rows ?? [],
                                columns: liveWidget.columns ?? {},
                                rowCount: liveWidget.row_count ?? 0,
                                metricSummary: liveWidget.metric_summary,
                                metricColumn: widget.metric_column,
                              })
                              if (metric.issue) {
                                return (
                                  <div
                                    role="alert"
                                    data-testid="metric-column-invalid-notice"
                                    className="flex flex-col gap-1 rounded-md border border-warning-border bg-warning-soft px-3 py-2.5 text-xs text-warning-soft-foreground"
                                  >
                                    <span className="font-semibold">{metric.label}</span>
                                    <span>{metric.issue}</span>
                                  </div>
                                )
                              }
                              return (
                                <div className="flex flex-col gap-2">
                                  <KpiCard
                                    label={metric.label}
                                    value={metric.value}
                                    description={
                                      metric.secondaryStats.length > 0
                                        ? metric.secondaryStats.map((s) => `${s.label} ${s.value}`).join(' · ')
                                        : undefined
                                    }
                                    className="border-0 p-1 shadow-none"
                                  />
                                </div>
                              )
                            })()
                          ) : widget.widget_type === DashboardWidgetWidgetType.table ? (
                            <DeliverableDataTable
                              title={widget.title}
                              columns={liveWidget.columns ?? {}}
                              rows={liveWidget.rows ?? []}
                              rowCount={liveWidget.row_count}
                              truncated={liveWidget.truncated}
                              linkageKeys={effectiveLinkageKeys}
                              activeLinkageFilters={linkage?.filters}
                              onTriggerLinkage={
                                effectiveLinkageKeys.length > 0
                                  ? (filters) => {
                                      handleTriggerLinkage(widget, filters)
                                    }
                                  : undefined
                              }
                            />
                          ) : (
                            <div className="flex min-w-0 flex-1 flex-col gap-2">
                              <DeliverableChart
                                chartType={resolveChartTypeFromConfig(widget.chart_config, 'bar')}
                                rows={liveWidget.rows ?? []}
                                columns={liveWidget.columns ?? {}}
                                chartConfig={widget.chart_config}
                                ariaLabel={`${widget.title} · ${DASHBOARD_CARD_VISUAL_LABELS[visualType]}`}
                                minHeight={230}
                                loading={dashboardDataQuery.isFetching}
                                linkageKeys={effectiveLinkageKeys}
                                enableBrush={canInteractDashboard}
                                isProtected={false}
                                truncated={liveWidget.truncated === true}
                                totalRowCount={liveWidget.row_count}
                                onTriggerLinkage={
                                  canInteractDashboard && effectiveLinkageKeys.length > 0
                                    ? (filters) => {
                                        handleTriggerLinkage(widget, filters)
                                      }
                                    : undefined
                                }
                                onCreateBranchFromSelection={
                                  widget.canvas_id &&
                                  widget.node_id &&
                                  onOpenCanvas &&
                                  !liveWidget.suppressed &&
                                  tenantId &&
                                  actorKey
                                    ? (selection) => {
                                        const targetCanvasId = widget.canvas_id
                                        const targetNodeId = widget.node_id
                                        if (!targetCanvasId || !targetNodeId) return
                                        stashPendingCanvasBranchHandoff({
                                          tenantId,
                                          actorKey,
                                          canvasId: targetCanvasId,
                                          expectedCanvasVersion:
                                            liveWidget.canvas_version ?? linkedCanvas?.version ?? null,
                                          sourceNodeId: targetNodeId,
                                          sourcePort: widget.port || 'output',
                                          predicates: selection.predicates,
                                        })
                                        onOpenCanvas(targetCanvasId)
                                      }
                                    : undefined
                                }
                              />
                              {quickLinkageOptions.length > 0 ? (
                                <div className="flex flex-wrap items-center gap-1 border-t border-separator pt-2">
                                  <span className="text-[11px] text-muted">点击维度联动：</span>
                                  {quickLinkageOptions.map((opt) => {
                                    const activeVal =
                                      linkage?.sourceWidgetId === widget.widget_id
                                        ? linkage.filters[opt.key]
                                        : undefined
                                    const active = Array.isArray(activeVal)
                                      ? activeVal.includes(opt.value)
                                      : activeVal === opt.value
                                    return (
                                      <Button
                                        key={`${opt.key}-${String(opt.value)}`}
                                        type="button"
                                        size="sm"
                                        variant={active ? 'primary' : 'outline'}
                                        aria-pressed={active}
                                        className="h-6 px-2 text-[11px]"
                                        onPress={() => {
                                          handleTriggerLinkage(widget, { [opt.key]: opt.value })
                                        }}
                                      >
                                        {String(opt.value)}
                                      </Button>
                                    )
                                  })}
                                </div>
                              ) : null}
                            </div>
                          )}
                        </div>
                        {activeDashboard.can_edit && !isPresentationMode ? (
                          <button
                            type="button"
                            data-testid={`dashboard-resize-handle-${widget.widget_id}`}
                            aria-label={`拖拽调整组件 ${widget.title} 尺寸（当前 ${String(clampedPos.w ?? 6)} 列 × ${String(clampedPos.h ?? 4)} 行）`}
                            title="按住右下角拖拽缩放尺寸"
                            onPointerDown={(event) => {
                              startPointerLayout(event, widget, 'resize')
                            }}
                            onPointerMove={handlePointerLayoutMove}
                            onPointerUp={finishPointerLayout}
                            onPointerCancel={finishPointerLayout}
                            className="absolute right-1 bottom-1 flex size-4 cursor-nwse-resize items-end justify-end rounded-xs text-muted/70 hover:text-accent focus-visible:outline-2 focus-visible:outline-accent"
                          >
                            <span className="block size-2.5 border-r-2 border-b-2 border-current" aria-hidden="true" />
                          </button>
                        ) : null}
                      </Card>
                    )
                  })}
                </div>
              )}
            </>
          )}
        </div>
      </div>

      {/* AI 建议仪表盘弹窗（绝不自动保存，须人工确认） */}
      <DashboardAiProposeModal
        isOpen={aiProposeModalOpen}
        canvases={canvases}
        projects={projects}
        canCreateDashboard={canCreate}
        canApplyToCurrentDraft={Boolean(activeDashboard?.can_edit)}
        isApplying={createMutation.isPending}
        onClose={() => {
          setAiProposeModalOpen(false)
        }}
        onConfirmCreate={handleConfirmCreateAiDashboard}
        onApplyToCurrentDraft={handleApplyAiProposalToDraft}
      />

      {/* 新建 / 编辑仪表盘元数据弹窗 */}
      {metaModal ? (
        <DashboardMetaModal
          key={`${metaModal.mode}-${metaModal.target?.id ?? 'new'}-${String(metaModal.target?.version ?? 0)}`}
          mode={metaModal.mode}
          isOpen
          initialDashboard={metaModal.target}
          projects={projects}
          isSubmitting={createMutation.isPending || updateMutation.isPending}
          submitError={metaModalError}
          onClose={() => {
            setMetaModal(null)
          }}
          onSubmitCreate={handleCreateDashboard}
          onSubmitEdit={handleEditDashboardMeta}
        />
      ) : null}

      {/* 添加 / 编辑组件卡片弹窗 */}
      {widgetModal && activeDashboard ? (
        <DashboardWidgetModal
          key={widgetModal.editing?.widget_id ?? `new-${String(displayedWidgets.length)}`}
          isOpen
          initialWidget={widgetModal.editing}
          existingWidgetIds={displayedWidgets.map((w) => w.widget_id)}
          canvases={canvases}
          onClose={() => {
            setWidgetModal(null)
          }}
          onSave={(savedWidget) => {
            updateDraft((prev) => {
              const exists = prev.widgets.some((w) => w.widget_id === savedWidget.widget_id)
              return {
                ...prev,
                widgets: exists
                  ? prev.widgets.map((w) => (w.widget_id === savedWidget.widget_id ? savedWidget : w))
                  : [...prev.widgets, savedWidget],
              }
            })
            setWidgetModal(null)
          }}
        />
      ) : null}

      {/* 全局筛选器配置弹窗 */}
      {filtersModalOpen && activeDashboard ? (
        <DashboardFiltersModal
          key={`filters-${activeDashboard.id}-${String(activeDashboard.version)}`}
          isOpen
          initialFilters={displayedGlobalFilters}
          canvases={canvases}
          onClose={() => {
            setFiltersModalOpen(false)
          }}
          onSave={(nextFilters) => {
            updateDraft((prev) => ({ ...prev, globalFilters: nextFilters }))
            const defaults = buildInitialFilterInputs(nextFilters)
            setFilterInputs(defaults)
            setFiltersModalOpen(false)
          }}
        />
      ) : null}

      {/* 仪表盘成果审核弹窗（按需懒加载） */}
      {reviewDrawerOpen && activeDashboard ? (
        <Suspense fallback={null}>
          <DeliverableReviewsDrawer
            isOpen
            targetKind="dashboard"
            targetId={activeDashboard.id}
            targetTitle={activeDashboard.name}
            canSubmit={activeDashboard.can_edit}
            onClose={() => {
              setReviewDrawerOpen(false)
            }}
          />
        </Suspense>
      ) : null}

      {/* 仪表盘细粒度内部分享弹窗（按需懒加载） */}
      {internalShareModalOpen && activeDashboard ? (
        <Suspense fallback={null}>
          <InternalShareModal
            isOpen
            assetType="dashboard"
            assetId={activeDashboard.id}
            assetName={activeDashboard.name}
            onClose={() => {
              setInternalShareModalOpen(false)
            }}
            onSaved={() => {
              setFeedback({ tone: 'success', message: `已更新仪表盘「${activeDashboard.name}」的内部分享配置` })
              void invalidateDashboards(activeDashboard.id)
            }}
          />
        </Suspense>
      ) : null}

      {/* 仪表盘外部只读分享与受控嵌入弹窗（按需懒加载） */}
      {shareModalOpen && activeDashboard ? (
        <Suspense fallback={null}>
          <ExternalShareModal
            isOpen
            targetKind="dashboard"
            targetId={activeDashboard.id}
            targetTitle={activeDashboard.name}
            targetVersion={activeDashboard.version}
            onClose={() => {
              setShareModalOpen(false)
            }}
          />
        </Suspense>
      ) : null}

      {/* 删除仪表盘居中确认弹窗 */}
      <AlertDialog.Backdrop
        isOpen={deleteTarget !== null}
        onOpenChange={(open) => {
          if (!open && !deleteMutation.isPending) {
            setDeleteTarget(null)
          }
        }}
      >
        <AlertDialog.Container placement="center" className="p-4 sm:p-6">
          <AlertDialog.Dialog className="w-full max-w-[480px] rounded-lg">
            <AlertDialog.CloseTrigger />
            <AlertDialog.Header>
              <AlertDialog.Icon status="danger" />
              <AlertDialog.Heading>确认删除多画布仪表盘？</AlertDialog.Heading>
            </AlertDialog.Header>
            <AlertDialog.Body className="flex flex-col gap-2">
              <p className="text-sm text-foreground">
                即将删除仪表盘 <strong>{deleteTarget?.name}</strong>，此操作不会影响所引用的底层分析画布或数据集。
              </p>
              {deleteMutation.isError ? (
                <Alert status="danger">
                  <Alert.Indicator />
                  <Alert.Content>
                    <Alert.Title>{formatDeliverableError(deleteMutation.error, '删除仪表盘失败')}</Alert.Title>
                  </Alert.Content>
                </Alert>
              ) : null}
            </AlertDialog.Body>
            <AlertDialog.Footer>
              <Button
                type="button"
                variant="outline"
                isDisabled={deleteMutation.isPending}
                onPress={() => {
                  setDeleteTarget(null)
                }}
              >
                取消
              </Button>
              <Button type="button" variant="danger" isPending={deleteMutation.isPending} onPress={handleConfirmDelete}>
                确认删除
              </Button>
            </AlertDialog.Footer>
          </AlertDialog.Dialog>
        </AlertDialog.Container>
      </AlertDialog.Backdrop>
    </div>
  )
}
