import { Alert, AlertDialog, Button, Card, Input, Label, Skeleton, Tabs, TextArea, TextField } from '@heroui/react'
import { useQueryClient } from '@tanstack/react-query'
import {
  ArrowDown,
  ArrowUp,
  BarChart3,
  BookTemplate,
  ClipboardCheck,
  Download,
  Eye,
  FileText,
  Gauge,
  History,
  Image as ImageIcon,
  ImagePlus,
  Lock,
  Palette,
  Pencil,
  RefreshCw,
  Save,
  Share2,
  ShieldCheck,
  Sparkles,
  Table2,
  Trash2,
  Type,
  Users,
} from 'lucide-react'
import { lazy, Suspense, useCallback, useMemo, useState } from 'react'
import { FileTrigger } from 'react-aria-components'
import { useStore } from 'zustand'

import {
  AnalysisReportMode,
  ReportBlockBlockType,
  ReportBlockConclusionCategory,
  type DynamicReportRenderResponse,
  type ReportBlock,
  type ReportCreate,
  type ReportExportFormat,
  type ReportItem,
  type ReportUpdate,
} from '@/api/generated/model'
import {
  downloadAnalysisReportBrandLogo,
  downloadAnalysisReportImage,
  downloadAnalysisReportStagedImage,
  exportAnalysisReportSnapshot,
  getGetAnalysisReportQueryKey,
  getGetAnalysisReportSnapshotQueryKey,
  getListAnalysisCanvasesQueryKey,
  getListAnalysisProjectsQueryKey,
  getListAnalysisReportSnapshotsQueryKey,
  getListAnalysisReportsQueryKey,
  useCreateAnalysisReport,
  useDeleteAnalysisReport,
  useGetAnalysisReport,
  useGetAnalysisReportSnapshot,
  useListAnalysisCanvases,
  useListAnalysisProjects,
  useListAnalysisReportSnapshots,
  useListAnalysisReports,
  usePublishAnalysisStaticReport,
  useRenderAnalysisDynamicReport,
  useUpdateAnalysisReport,
  useUploadAnalysisReportImage,
} from '@/api/generated/react-query/analysis/analysis'
import { ProChip } from '@/components/common/ProChip'
import { ProSelect } from '@/components/common/ProSelect'
import type { RichTextAssetFetcher } from '@/components/common/rich-text/types'
import { AuthenticatedImageFigure } from '@/features/analysis-deliverables/components/AuthenticatedImageFigure'
import { ReportBrandBanner, ReportBrandFooter } from '@/features/analysis-deliverables/components/ReportBrandBanner'
import { ReportRichTextEditor } from '@/features/analysis-deliverables/components/ReportRichText'
import { ScopeFilterBar } from '@/features/analysis-deliverables/components/ScopeFilterBar'
import { RenderedBlockCard } from '@/features/analysis-deliverables/reports/RenderedBlockCard'
import { ReportBrandSettingsModal } from '@/features/analysis-deliverables/reports/ReportBrandSettingsModal'
import {
  ReportTemplatesLibraryModal,
  SaveReportAsTemplateModal,
} from '@/features/analysis-deliverables/reports/ReportTemplatesModal'
import {
  CONCLUSION_CATEGORY_LABELS,
  CONCLUSION_CATEGORY_OPTIONS,
  CONCLUSION_CATEGORY_TONES,
  collectReportParameters,
  createEmptyReportBlock,
  EXPORT_FORMAT_META,
  formatParameterScalarInput,
  PARAMETER_KIND_LABELS,
  parseParameterScalarValue,
  parseSnapshotEvidence,
  REPORT_BLOCK_TYPE_LABELS,
  REPORT_CHART_TYPE_OPTIONS,
  REPORT_MODE_LABELS,
  REPORT_MODE_OPTIONS,
  validateAndNormalizeReportBlocks,
  type ParameterScalarValue,
} from '@/features/analysis-deliverables/reports/report-helpers'
import { ReportMetaModal } from '@/features/analysis-deliverables/reports/ReportMetaModal'
import { ReportPublishModal } from '@/features/analysis-deliverables/reports/ReportPublishModal'
import {
  COMMON_PORT_OPTIONS,
  getCanvasNodeOptions,
  getDefaultCanvasNodeId,
} from '@/features/analysis-deliverables/utils/canvas-helpers'
import { resolveChartTypeFromConfig } from '@/features/analysis-deliverables/utils/chart-builder'
import { formatDeliverableError, isPermissionDeniedError } from '@/features/analysis-deliverables/utils/errors'
import {
  buildScopeFilterOptions,
  buildScopeQueryParams,
  resolveScopeLabel,
  SCOPE_ALL,
} from '@/features/analysis-deliverables/utils/scope'
import { parseContentDispositionFileName, triggerBrowserBlobDownload } from '@/lib/download'
import { formatDateTime, formatDateTimeMinute, formatNumber } from '@/lib/format'
import { withTenantQueryKey } from '@/lib/query-client'
import { sessionManager } from '@/lib/session-manager'

const DeliverableReviewsDrawer = lazy(() => import('@/features/analysis-deliverables/DeliverableReviewsDrawer'))
const ExternalShareModal = lazy(() => import('@/features/analysis-deliverables/ExternalShareModal'))
const InternalShareModal = lazy(() => import('@/features/analysis-deliverables/InternalShareModal'))

export interface ReportsPageProps {
  onOpenCanvas?: (canvasId: string) => void
}

type StudioTab = 'editor' | 'live' | 'snapshots'

interface DraftReportEdits {
  reportId: string
  baseVersion: number
  mode: AnalysisReportMode
  blocks: ReportBlock[]
}

export function ReportsPage({ onOpenCanvas }: ReportsPageProps) {
  const queryClient = useQueryClient()
  const tenantId = useStore(sessionManager.store, (state) => state.session?.tenant?.tenant_id ?? null)

  const [scope, setScope] = useState<string>(SCOPE_ALL)
  const [keyword, setKeyword] = useState('')
  const [selectedReportId, setSelectedReportId] = useState<string | null>(() => {
    if (typeof window === 'undefined') return null
    const params = new URLSearchParams(window.location.search)
    return params.get('reportId')?.trim() || null
  })
  const [activeTab, setActiveTab] = useState<StudioTab>('editor')
  const [draftEdits, setDraftEdits] = useState<DraftReportEdits | null>(null)
  const [liveRenderResult, setLiveRenderResult] = useState<DynamicReportRenderResponse | null>(null)
  const [selectedSnapshotVersion, setSelectedSnapshotVersion] = useState<number | null>(null)
  const [paramInputsByReport, setParamInputsByReport] = useState<Record<string, Record<string, string>>>({})
  const [stagedImageIds, setStagedImageIds] = useState<ReadonlySet<string>>(() => new Set())
  const [uploadingBlockImageId, setUploadingBlockImageId] = useState<string | null>(null)

  const [metaModal, setMetaModal] = useState<{ mode: 'create' | 'edit'; target: ReportItem | null } | null>(null)
  const [publishModalOpen, setPublishModalOpen] = useState(false)
  const [reviewDrawerOpen, setReviewDrawerOpen] = useState(false)
  const [internalShareModalOpen, setInternalShareModalOpen] = useState(false)
  const [shareModalOpen, setShareModalOpen] = useState(false)
  const [templatesModalOpen, setTemplatesModalOpen] = useState(false)
  const [saveAsTemplateOpen, setSaveAsTemplateOpen] = useState(false)
  const [brandModalOpen, setBrandModalOpen] = useState(false)
  const [deleteTarget, setDeleteTarget] = useState<ReportItem | null>(null)
  const [exportingFormat, setExportingFormat] = useState<ReportExportFormat | null>(null)
  const [feedback, setFeedback] = useState<{ tone: 'success' | 'danger'; message: string } | null>(null)

  const uploadImageMutation = useUploadAnalysisReportImage()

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
  const canvasOptions = useMemo(
    () => canvases.map((c) => ({ value: c.id, label: c.name, meta: `v${String(c.version)}` })),
    [canvases],
  )

  const listQuery = useListAnalysisReports(scopeParams, {
    query: { queryKey: withTenantQueryKey(getListAnalysisReportsQueryKey(scopeParams), tenantId) },
  })
  const rawItems = useMemo(() => (listQuery.data?.status === 200 ? listQuery.data.data.items : []), [listQuery.data])
  const canCreate = listQuery.data?.status === 200 ? listQuery.data.data.can_create : false

  const filteredItems = useMemo(() => {
    const q = keyword.trim().toLowerCase()
    if (!q) {
      return rawItems
    }
    return rawItems.filter(
      (item) =>
        item.title.toLowerCase().includes(q) ||
        (item.description ?? '').toLowerCase().includes(q) ||
        REPORT_MODE_LABELS[item.mode].includes(q),
    )
  }, [keyword, rawItems])

  const effectiveSelectedId = useMemo(() => {
    if (selectedReportId && filteredItems.some((item) => item.id === selectedReportId)) {
      return selectedReportId
    }
    return filteredItems[0]?.id ?? null
  }, [filteredItems, selectedReportId])

  const detailQuery = useGetAnalysisReport(effectiveSelectedId ?? '', {
    query: {
      enabled: Boolean(effectiveSelectedId),
      queryKey: withTenantQueryKey(getGetAnalysisReportQueryKey(effectiveSelectedId ?? ''), tenantId),
    },
  })

  const activeReport: ReportItem | null =
    detailQuery.data?.status === 200
      ? detailQuery.data.data
      : (filteredItems.find((item) => item.id === effectiveSelectedId) ?? null)

  const hasUnsavedDraft =
    draftEdits !== null &&
    activeReport !== null &&
    draftEdits.reportId === activeReport.id &&
    draftEdits.baseVersion === activeReport.version

  const displayedMode: AnalysisReportMode = hasUnsavedDraft
    ? draftEdits.mode
    : (activeReport?.mode ?? AnalysisReportMode.dynamic)

  const displayedBlocks = useMemo<ReportBlock[]>(() => {
    if (hasUnsavedDraft) {
      return draftEdits.blocks
    }
    return activeReport?.blocks ?? []
  }, [activeReport?.blocks, draftEdits, hasUnsavedDraft])

  const reportParamSchema = useMemo(
    () => collectReportParameters(displayedBlocks, canvases),
    [canvases, displayedBlocks],
  )
  const currentParamInputs = useMemo<Record<string, string>>(
    () => (activeReport ? (paramInputsByReport[activeReport.id] ?? {}) : {}),
    [activeReport, paramInputsByReport],
  )

  const handleUpdateRuntimeParamInput = (paramName: string, nextValue: string) => {
    if (!activeReport) return
    setParamInputsByReport((prev) => ({
      ...prev,
      [activeReport.id]: {
        ...(prev[activeReport.id] ?? {}),
        [paramName]: nextValue,
      },
    }))
  }

  const resolveRuntimeParameters = ():
    { ok: true; values: Record<string, ParameterScalarValue> } | { ok: false; error: string } => {
    const resolved: Record<string, ParameterScalarValue> = {}
    for (const conflict of reportParamSchema.conflictingParams) {
      const missingBlock = displayedBlocks.find((blk) => {
        if (!blk.canvas_id) return false
        const canvas = canvases.find((c) => c.id === blk.canvas_id)
        if (!canvas?.parameters?.some((p) => p.name === conflict.name)) return false
        const val = blk.parameters?.[conflict.name]
        return formatParameterScalarInput(val).trim() === ''
      })
      if (missingBlock) {
        return {
          ok: false,
          error: `参数「${conflict.name}」在多张画布中类型冲突，请先在内容块「${missingBlock.title || missingBlock.block_id}」中单独配置块级参数并保存`,
        }
      }
    }
    for (const param of reportParamSchema.sharedParams) {
      const raw = currentParamInputs[param.name] ?? ''
      if (!raw.trim()) {
        if (!param.allBlocksHaveDefault) {
          return {
            ok: false,
            error: `请填写报告运行参数「${param.name}」（${PARAMETER_KIND_LABELS[param.kind]}）`,
          }
        }
        continue
      }
      const parsed = parseParameterScalarValue(raw, param.kind)
      if (!parsed.ok) {
        return { ok: false, error: `报告运行参数「${param.name}」${parsed.error}` }
      }
      resolved[param.name] = parsed.value
    }
    return { ok: true, values: resolved }
  }

  const snapshotsQuery = useListAnalysisReportSnapshots(activeReport?.id ?? '', {
    query: {
      enabled: Boolean(activeReport?.id),
      queryKey: withTenantQueryKey(getListAnalysisReportSnapshotsQueryKey(activeReport?.id ?? ''), tenantId),
    },
  })
  const snapshots = useMemo(() => {
    const items = snapshotsQuery.data?.status === 200 ? snapshotsQuery.data.data.items : []
    return [...items].sort((a, b) => b.publish_version - a.publish_version)
  }, [snapshotsQuery.data])

  const effectiveSnapshotVersion = useMemo(() => {
    if (selectedSnapshotVersion !== null && snapshots.some((s) => s.publish_version === selectedSnapshotVersion)) {
      return selectedSnapshotVersion
    }
    return snapshots[0]?.publish_version ?? null
  }, [selectedSnapshotVersion, snapshots])

  const snapshotDetailQuery = useGetAnalysisReportSnapshot(activeReport?.id ?? '', effectiveSnapshotVersion ?? 0, {
    query: {
      enabled: Boolean(activeReport?.id) && effectiveSnapshotVersion !== null && activeTab === 'snapshots',
      queryKey: withTenantQueryKey(
        getGetAnalysisReportSnapshotQueryKey(activeReport?.id ?? '', effectiveSnapshotVersion ?? 0),
        tenantId,
      ),
    },
  })
  const snapshotDetail = snapshotDetailQuery.isError
    ? null
    : snapshotDetailQuery.data?.status === 200
      ? snapshotDetailQuery.data.data
      : null
  const parsedEvidence = useMemo(() => parseSnapshotEvidence(snapshotDetail?.evidence), [snapshotDetail?.evidence])

  const createMutation = useCreateAnalysisReport()
  const updateMutation = useUpdateAnalysisReport()
  const deleteMutation = useDeleteAnalysisReport()
  const renderDynamicMutation = useRenderAnalysisDynamicReport()
  const publishStaticMutation = usePublishAnalysisStaticReport()

  const invalidateReports = async (reportId?: string) => {
    await queryClient.invalidateQueries({ queryKey: ['/api/v1/tenant/analysis/reports'] })
    if (reportId) {
      await queryClient.invalidateQueries({ queryKey: getGetAnalysisReportQueryKey(reportId) })
      await queryClient.invalidateQueries({ queryKey: getListAnalysisReportSnapshotsQueryKey(reportId) })
    }
  }

  const selectReport = (item: ReportItem) => {
    setSelectedReportId(item.id)
    setDraftEdits(null)
    setLiveRenderResult(null)
    setSelectedSnapshotVersion(null)
    setStagedImageIds(new Set())
    setFeedback(null)
  }

  const updateDraft = (
    updater: (prev: { mode: AnalysisReportMode; blocks: ReportBlock[] }) => {
      mode: AnalysisReportMode
      blocks: ReportBlock[]
    },
  ) => {
    if (!activeReport) {
      return
    }
    const base = hasUnsavedDraft
      ? { mode: draftEdits.mode, blocks: draftEdits.blocks }
      : { mode: activeReport.mode, blocks: [...(activeReport.blocks ?? [])] }
    const next = updater(base)
    setDraftEdits({
      reportId: activeReport.id,
      baseVersion: activeReport.version,
      mode: next.mode,
      blocks: next.blocks,
    })
  }

  const handleAddBlock = (blockType: ReportBlockBlockType) => {
    const firstCanvas = canvases[0]
    const defaultCanvas = firstCanvas ? { id: firstCanvas.id, nodeId: getDefaultCanvasNodeId(firstCanvas) } : undefined
    updateDraft((prev) => ({
      ...prev,
      blocks: [...prev.blocks, createEmptyReportBlock(blockType, prev.blocks.length, defaultCanvas)],
    }))
  }

  const handleUpdateBlock = (blockId: string, patch: Partial<ReportBlock>) => {
    const current = displayedBlocks.find((block) => block.block_id === blockId)
    if (!current) {
      return
    }
    const changed = (Object.keys(patch) as Array<keyof ReportBlock>).some((key) => current[key] !== patch[key])
    if (!changed) {
      return
    }
    updateDraft((prev) => ({
      ...prev,
      blocks: prev.blocks.map((block) => (block.block_id === blockId ? { ...block, ...patch } : block)),
    }))
  }

  const handleMoveBlock = (index: number, delta: -1 | 1) => {
    const target = index + delta
    if (target < 0 || target >= displayedBlocks.length) {
      return
    }
    updateDraft((prev) => {
      const copy = [...prev.blocks]
      const current = copy[index]
      const swap = copy[target]
      if (!current || !swap) {
        return prev
      }
      copy[index] = swap
      copy[target] = current
      return { ...prev, blocks: copy }
    })
  }

  const handleDeleteBlock = (blockId: string) => {
    updateDraft((prev) => ({
      ...prev,
      blocks: prev.blocks.filter((b) => b.block_id !== blockId),
    }))
  }

  const handleSaveReportDraft = (afterSave?: () => void) => {
    if (!activeReport) {
      return
    }
    const checked = validateAndNormalizeReportBlocks(displayedBlocks)
    if (!checked.ok) {
      setFeedback({ tone: 'danger', message: checked.error })
      return
    }
    setFeedback(null)
    updateMutation.mutate(
      {
        reportId: activeReport.id,
        data: {
          version: activeReport.version,
          mode: displayedMode,
          blocks: checked.blocks,
        },
      },
      {
        onSuccess: (res) => {
          if (res.status === 200) {
            setDraftEdits(null)
            setStagedImageIds(new Set())
            setFeedback({ tone: 'success', message: `已保存分析报告（v${String(res.data.version)}）` })
            void invalidateReports(activeReport.id).then(() => {
              afterSave?.()
            })
          }
        },
        onError: (err) => {
          setFeedback({ tone: 'danger', message: formatDeliverableError(err, '保存分析报告失败') })
        },
      },
    )
  }

  const handleRenderDynamic = () => {
    if (!activeReport) {
      return
    }
    if (hasUnsavedDraft) {
      setFeedback({ tone: 'danger', message: '请先点击「保存草稿」，再执行动态实时刷新' })
      return
    }
    const resolved = resolveRuntimeParameters()
    if (!resolved.ok) {
      setFeedback({ tone: 'danger', message: resolved.error })
      return
    }
    setFeedback(null)
    renderDynamicMutation.mutate(
      { reportId: activeReport.id, data: { parameter_values: resolved.values } },
      {
        onSuccess: (res) => {
          if (res.status === 200) {
            setLiveRenderResult(res.data)
            setActiveTab('live')
            setFeedback({ tone: 'success', message: '已按最新画布与实时权限完成动态刷新' })
          }
        },
        onError: (err) => {
          setFeedback({ tone: 'danger', message: formatDeliverableError(err, '动态渲染分析报告失败') })
        },
      },
    )
  }

  const handleOpenPublishModal = () => {
    const resolved = resolveRuntimeParameters()
    if (!resolved.ok) {
      setFeedback({ tone: 'danger', message: resolved.error })
      return
    }
    setFeedback(null)
    publishStaticMutation.reset()
    setPublishModalOpen(true)
  }

  const handleConfirmPublishStatic = (publishNote: string | null) => {
    if (!activeReport) {
      return
    }
    const resolved = resolveRuntimeParameters()
    if (!resolved.ok) {
      setFeedback({ tone: 'danger', message: resolved.error })
      setPublishModalOpen(false)
      return
    }
    setFeedback(null)
    publishStaticMutation.mutate(
      {
        reportId: activeReport.id,
        data: {
          version: activeReport.version,
          publish_note: publishNote,
          parameter_values: resolved.values,
        },
      },
      {
        onSuccess: (res) => {
          if (res.status === 200) {
            setPublishModalOpen(false)
            setSelectedSnapshotVersion(res.data.publish_version)
            setActiveTab('snapshots')
            setFeedback({
              tone: 'success',
              message: `已封版发布不可变静态快照 v${String(res.data.publish_version)}`,
            })
            void invalidateReports(activeReport.id)
          }
        },
      },
    )
  }

  const handleExportSnapshot = async (format: ReportExportFormat, extension: string) => {
    if (!activeReport || effectiveSnapshotVersion === null) {
      return
    }
    setExportingFormat(format)
    setFeedback(null)
    try {
      const response = await exportAnalysisReportSnapshot(activeReport.id, effectiveSnapshotVersion, {
        export_format: format,
      })
      if (response.status === 200) {
        const headerFileName = parseContentDispositionFileName(response.headers.get('content-disposition'))
        const fallbackName = `${activeReport.title}-v${String(effectiveSnapshotVersion)}.${extension}`
        triggerBrowserBlobDownload(response.data, headerFileName || fallbackName)
        setFeedback({ tone: 'success', message: `已开始下载静态报告快照（${format.toUpperCase()}）` })
      }
    } catch (error) {
      setFeedback({ tone: 'danger', message: formatDeliverableError(error, '导出静态报告快照失败') })
    } finally {
      setExportingFormat(null)
    }
  }

  const handleCreateReport = (payload: ReportCreate) => {
    setFeedback(null)
    createMutation.mutate(
      { data: payload },
      {
        onSuccess: (res) => {
          if (res.status === 200) {
            setMetaModal(null)
            setSelectedReportId(res.data.id)
            setDraftEdits(null)
            setLiveRenderResult(null)
            setSelectedSnapshotVersion(null)
            setStagedImageIds(new Set())
            setActiveTab('editor')
            setFeedback({ tone: 'success', message: '已创建协作分析报告，请开始编排内容块' })
            void invalidateReports(res.data.id)
          }
        },
      },
    )
  }

  const handleEditReportMeta = (reportId: string, payload: ReportUpdate) => {
    setFeedback(null)
    updateMutation.mutate(
      { reportId, data: payload },
      {
        onSuccess: (res) => {
          if (res.status === 200) {
            setMetaModal(null)
            setDraftEdits(null)
            setFeedback({ tone: 'success', message: '已更新报告标题与模式' })
            void invalidateReports(reportId)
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
      { reportId: deleteTarget.id, params: { version: deleteTarget.version } },
      {
        onSuccess: () => {
          const removedId = deleteTarget.id
          setDeleteTarget(null)
          setDraftEdits(null)
          setLiveRenderResult(null)
          if (selectedReportId === removedId) {
            setSelectedReportId(null)
          }
          setFeedback({ tone: 'success', message: `已删除分析报告「${deleteTarget.title}」` })
          void invalidateReports(removedId)
        },
      },
    )
  }

  const activeReportId = activeReport?.id ?? null

  const handleUploadControlledImage = useCallback(
    async (file: File): Promise<{ fileId: string; alt: string } | null> => {
      try {
        const res = await uploadImageMutation.mutateAsync({ data: { file } })
        if (res.status === 200) {
          setStagedImageIds((prev) => new Set(prev).add(res.data.file_id))
          return { fileId: res.data.file_id, alt: res.data.original_name || file.name }
        }
        return null
      } catch (error) {
        throw new Error(formatDeliverableError(error, '上传受控图片失败，仅支持 PNG/JPG/WEBP/GIF 格式'), {
          cause: error,
        })
      }
    },
    [uploadImageMutation],
  )

  const fetchEditorOrLiveReportAsset = useCallback<RichTextAssetFetcher>(
    async (fileId, signal) => {
      if (stagedImageIds.has(fileId)) {
        const staged = await downloadAnalysisReportStagedImage(fileId, { signal })
        if (staged.status === 200) return staged.data
      }
      if (activeReportId) {
        const saved = await downloadAnalysisReportImage(activeReportId, fileId, undefined, { signal })
        if (saved.status === 200) return saved.data
      }
      const fallback = await downloadAnalysisReportStagedImage(fileId, { signal })
      if (fallback.status === 200) return fallback.data
      throw new Error('加载受控图片失败')
    },
    [activeReportId, stagedImageIds],
  )

  const fetchBrandLogoForLive = useCallback<RichTextAssetFetcher>(async (_fileId, signal) => {
    const res = await downloadAnalysisReportBrandLogo(undefined, { signal })
    if (res.status === 200) return res.data
    throw new Error('加载品牌 Logo 失败')
  }, [])

  const fetchSnapshotAsset = useCallback<RichTextAssetFetcher>(
    async (fileId, signal) => {
      if (!activeReportId || effectiveSnapshotVersion === null) {
        throw new Error('缺少静态快照版本')
      }
      const res = await downloadAnalysisReportImage(
        activeReportId,
        fileId,
        { publish_version: effectiveSnapshotVersion },
        { signal },
      )
      if (res.status === 200) return res.data
      throw new Error('加载静态快照图片失败')
    },
    [activeReportId, effectiveSnapshotVersion],
  )

  const activeLiveRender =
    liveRenderResult && activeReport && liveRenderResult.report_id === activeReport.id ? liveRenderResult : null

  const metaModalError =
    metaModal?.mode === 'create'
      ? createMutation.error
        ? formatDeliverableError(createMutation.error, '新建分析报告失败')
        : null
      : updateMutation.error
        ? formatDeliverableError(updateMutation.error, '更新分析报告失败')
        : null

  return (
    <div className="flex min-w-0 flex-col gap-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="min-w-0">
          <h1 className="text-base font-semibold text-foreground">协作分析报告</h1>
          <p className="text-xs text-muted">
            编排富文本、多画布图表/表格/指标与带口径分类的 AI 结论；支持动态实时刷新与静态封版不漂移导出。
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2 text-xs text-muted tabular-nums">
          <span>可见报告 {formatNumber(rawItems.length)} 篇</span>
          <Button
            type="button"
            size="sm"
            variant="outline"
            data-testid="open-report-templates-btn"
            onPress={() => {
              setTemplatesModalOpen(true)
            }}
          >
            <BookTemplate className="size-3.5" aria-hidden="true" />
            <span>模板库</span>
          </Button>
          <Button
            type="button"
            size="sm"
            variant="outline"
            data-testid="open-report-brand-settings-btn"
            onPress={() => {
              setBrandModalOpen(true)
            }}
          >
            <Palette className="size-3.5" aria-hidden="true" />
            <span>品牌样式</span>
          </Button>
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
          setSelectedReportId(null)
          setDraftEdits(null)
          setLiveRenderResult(null)
        }}
        scopeOptions={scopeOptions}
        keyword={keyword}
        onKeywordChange={setKeyword}
        searchPlaceholder="搜索报告标题或说明…"
        onRefresh={() => {
          void listQuery.refetch()
          if (effectiveSelectedId) {
            void detailQuery.refetch()
            void snapshotsQuery.refetch()
          }
        }}
        isRefreshing={listQuery.isFetching}
        createLabel="新建报告"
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
            <Alert.Title>{formatDeliverableError(listQuery.error, '加载报告列表失败')}</Alert.Title>
          </Alert.Content>
        </Alert>
      ) : null}

      <div className="grid min-w-0 grid-cols-1 gap-3 xl:grid-cols-[296px_minmax(0,1fr)]">
        {/* 左侧报告列表 */}
        <Card className="flex min-w-0 flex-col gap-2 rounded-lg border border-separator bg-surface p-3">
          <div className="flex items-center justify-between border-b border-separator pb-2">
            <span className="text-xs font-semibold text-foreground">分析报告列表</span>
            <span className="text-xs text-muted tabular-nums">共 {formatNumber(filteredItems.length)} 篇</span>
          </div>

          {listQuery.isPending ? (
            <div className="flex flex-col gap-2">
              <Skeleton className="h-16 w-full rounded-md" />
              <Skeleton className="h-16 w-full rounded-md" />
            </div>
          ) : filteredItems.length === 0 ? (
            <div className="flex flex-col items-center gap-2 rounded-md border border-dashed border-separator bg-surface-secondary px-4 py-8 text-center">
              <FileText className="size-6 text-muted" aria-hidden="true" />
              <p className="text-sm font-medium text-foreground">暂无可见分析报告</p>
              <p className="text-xs text-muted">点击「新建报告」开始组合多画布分析结果与业务结论。</p>
            </div>
          ) : (
            <div className="flex flex-col gap-1.5" role="listbox" aria-label="协作分析报告列表">
              {filteredItems.map((item) => {
                const isSelected = item.id === effectiveSelectedId
                return (
                  <button
                    key={item.id}
                    type="button"
                    role="option"
                    aria-selected={isSelected}
                    onClick={() => {
                      selectReport(item)
                    }}
                    className={`flex w-full flex-col gap-1.5 rounded-md border p-2.5 text-left transition-colors focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent motion-reduce:transition-none ${
                      isSelected
                        ? 'border-accent-border bg-accent-soft text-accent-soft-foreground'
                        : 'border-separator bg-surface text-foreground hover:bg-surface-secondary'
                    }`}
                  >
                    <div className="flex min-w-0 items-center justify-between gap-2">
                      <span className="truncate text-sm font-medium text-foreground" title={item.title}>
                        {item.title}
                      </span>
                      <span className="shrink-0 rounded-sm border border-separator bg-surface px-1.5 py-0.5 font-mono text-[11px] text-foreground tabular-nums">
                        v{item.version}
                      </span>
                    </div>
                    <div className="flex flex-wrap items-center gap-1.5">
                      <ProChip tone={item.mode === AnalysisReportMode.static ? 'success' : 'accent'}>
                        {REPORT_MODE_LABELS[item.mode]}
                      </ProChip>
                      {item.latest_published_version > 0 ? (
                        <ProChip tone="success">已封版 v{item.latest_published_version}</ProChip>
                      ) : null}
                      <span className="truncate text-[11px] text-muted">
                        {resolveScopeLabel(item.project_id, projectMap)}
                      </span>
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

        {/* 右侧报告工作室 */}
        <Card className="flex min-w-0 flex-col gap-3 rounded-lg border border-separator bg-surface p-4">
          {!activeReport ? (
            <div className="flex min-h-[280px] flex-col items-center justify-center gap-2 text-center">
              <FileText className="size-8 text-muted" aria-hidden="true" />
              <p className="text-sm font-medium text-foreground">请选择左侧分析报告进入协作工作室</p>
              <p className="text-xs text-muted">支持动态实时刷新与静态不可变快照封版及多格式导出。</p>
            </div>
          ) : (
            <>
              {/* 顶部报告标题与核心动作栏 */}
              <div className="flex flex-wrap items-start justify-between gap-3 border-b border-separator pb-3">
                <div className="flex min-w-0 flex-col gap-1">
                  <div className="flex flex-wrap items-center gap-2">
                    <h2 className="text-base font-semibold text-foreground">{activeReport.title}</h2>
                    <ProChip tone={displayedMode === AnalysisReportMode.static ? 'success' : 'accent'}>
                      {REPORT_MODE_LABELS[displayedMode]}
                    </ProChip>
                    <ProChip tone="default">定义 v{activeReport.version}</ProChip>
                    {activeReport.latest_published_version > 0 ? (
                      <ProChip tone="success">已封版 v{activeReport.latest_published_version}</ProChip>
                    ) : null}
                    {hasUnsavedDraft ? <ProChip tone="warning">草稿未保存</ProChip> : null}
                  </div>
                  {activeReport.description ? <p className="text-xs text-muted">{activeReport.description}</p> : null}
                </div>

                <div className="flex shrink-0 flex-wrap items-center gap-1.5">
                  {displayedMode === AnalysisReportMode.dynamic ? (
                    <Button
                      type="button"
                      size="sm"
                      variant="primary"
                      isPending={renderDynamicMutation.isPending}
                      isDisabled={activeReport.can_run === false}
                      onPress={handleRenderDynamic}
                    >
                      <RefreshCw className="size-3.5" aria-hidden="true" />
                      <span>实时刷新</span>
                    </Button>
                  ) : (
                    <Button
                      type="button"
                      size="sm"
                      variant="primary"
                      isDisabled={
                        !activeReport.can_edit ||
                        activeReport.can_run === false ||
                        activeReport.can_export === false ||
                        hasUnsavedDraft
                      }
                      onPress={handleOpenPublishModal}
                    >
                      <ShieldCheck className="size-3.5" aria-hidden="true" />
                      <span>封版发布</span>
                    </Button>
                  )}

                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    data-testid="open-report-review-btn"
                    onPress={() => {
                      setReviewDrawerOpen(true)
                    }}
                  >
                    <ClipboardCheck className="size-3.5" aria-hidden="true" />
                    <span>成果审核</span>
                  </Button>

                  {activeReport.can_reshare ? (
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      data-testid="open-report-internal-share-btn"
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
                    isDisabled={
                      effectiveSnapshotVersion === null ||
                      activeReport.can_reshare === false ||
                      activeReport.can_export === false
                    }
                    data-testid="open-report-share-btn"
                    onPress={() => {
                      setShareModalOpen(true)
                    }}
                  >
                    <Share2 className="size-3.5" aria-hidden="true" />
                    <span>外部分享</span>
                  </Button>

                  {activeReport.can_edit && activeReport.can_reshare ? (
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      data-testid="open-save-as-template-btn"
                      onPress={() => {
                        setSaveAsTemplateOpen(true)
                      }}
                    >
                      <BookTemplate className="size-3.5" aria-hidden="true" />
                      <span>存为模板</span>
                    </Button>
                  ) : null}

                  {activeReport.can_edit ? (
                    <>
                      {hasUnsavedDraft ? (
                        <Button
                          type="button"
                          size="sm"
                          variant="secondary"
                          isPending={updateMutation.isPending}
                          onPress={() => {
                            handleSaveReportDraft()
                          }}
                        >
                          <Save className="size-3.5" aria-hidden="true" />
                          <span>保存草稿</span>
                        </Button>
                      ) : null}
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        onPress={() => {
                          updateMutation.reset()
                          setMetaModal({ mode: 'edit', target: activeReport })
                        }}
                      >
                        <Pencil className="size-3.5" aria-hidden="true" />
                        <span>报告设置</span>
                      </Button>
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        className="text-danger"
                        onPress={() => {
                          deleteMutation.reset()
                          setDeleteTarget(activeReport)
                        }}
                      >
                        <Trash2 className="size-3.5" aria-hidden="true" />
                        <span>删除</span>
                      </Button>
                    </>
                  ) : null}
                </div>
              </div>

              {reportParamSchema.sharedParams.length > 0 || reportParamSchema.conflictingParams.length > 0 ? (
                <div
                  data-testid="report-runtime-parameters"
                  className="flex flex-col gap-2.5 rounded-md border border-separator bg-surface-secondary p-3"
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <span className="text-xs font-semibold text-foreground">
                      报告运行参数（动态实时刷新与静态封版发布共用）
                    </span>
                    <span className="text-[11px] text-muted">
                      参数值将真实透传至各引用配方画布并固化进静态发布快照依据
                    </span>
                  </div>

                  {reportParamSchema.conflictingParams.length > 0 ? (
                    <Alert status="warning" data-testid="report-parameter-conflict-alert">
                      <Alert.Indicator />
                      <Alert.Content>
                        <Alert.Title>检测到跨画布同名参数类型冲突</Alert.Title>
                        <Alert.Description>
                          {reportParamSchema.conflictingParams
                            .map(
                              (c) =>
                                `参数「${c.name}」在多张画布声明了不同类型（${c.declarations
                                  .map((d) => `${d.canvasName}:${PARAMETER_KIND_LABELS[d.kind]}`)
                                  .join(' / ')}）`,
                            )
                            .join('；')}
                          。请勿通过报告级共享参数传值，请在下方对应内容块的「块级参数配置」中按各自画布类型分别填值并保存。
                        </Alert.Description>
                      </Alert.Content>
                    </Alert>
                  ) : null}

                  {reportParamSchema.sharedParams.length > 0 ? (
                    <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2 lg:grid-cols-3">
                      {reportParamSchema.sharedParams.map((param) => (
                        <TextField
                          key={param.name}
                          isRequired={!param.allBlocksHaveDefault}
                          isDisabled={activeReport.can_interact === false}
                          value={currentParamInputs[param.name] ?? ''}
                          onChange={(val) => {
                            handleUpdateRuntimeParamInput(param.name, val)
                          }}
                        >
                          <Label>
                            {param.name}（{PARAMETER_KIND_LABELS[param.kind]}
                            {param.allBlocksHaveDefault ? '·可留空沿用块默认' : '·必填'}）
                          </Label>
                          <Input
                            inputMode={param.kind === 'number' ? 'decimal' : undefined}
                            placeholder={
                              param.kind === 'number'
                                ? `输入数字，如 100（${param.canvasNames.join('、')}）`
                                : `输入${PARAMETER_KIND_LABELS[param.kind]}取值（${param.canvasNames.join('、')}）`
                            }
                          />
                        </TextField>
                      ))}
                    </div>
                  ) : null}
                </div>
              ) : null}

              <Tabs
                selectedKey={activeTab}
                onSelectionChange={(key) => {
                  setActiveTab(String(key) as StudioTab)
                }}
              >
                <Tabs.ListContainer>
                  <Tabs.List aria-label="报告工作室视图">
                    <Tabs.Tab id="editor">
                      <Pencil className="me-1 inline size-3.5" aria-hidden="true" />
                      文档块编排（{formatNumber(displayedBlocks.length)}）
                      <Tabs.Indicator />
                    </Tabs.Tab>
                    <Tabs.Tab id="live">
                      <Eye className="me-1 inline size-3.5" aria-hidden="true" />
                      动态实时预览
                      <Tabs.Indicator />
                    </Tabs.Tab>
                    <Tabs.Tab id="snapshots">
                      <History className="me-1 inline size-3.5" aria-hidden="true" />
                      静态快照与导出（{formatNumber(snapshots.length)}）
                      <Tabs.Indicator />
                    </Tabs.Tab>
                  </Tabs.List>
                </Tabs.ListContainer>

                {/* Tab 1: 多块文档编排器 */}
                <Tabs.Panel id="editor" className="flex flex-col gap-3 pt-3">
                  {activeReport.can_edit && activeReport.can_reshare ? (
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      data-testid="open-save-as-template-btn"
                      onPress={() => {
                        setSaveAsTemplateOpen(true)
                      }}
                    >
                      <BookTemplate className="size-3.5" aria-hidden="true" />
                      <span>存为模板</span>
                    </Button>
                  ) : null}

                  {activeReport.can_edit ? (
                    <div className="flex flex-wrap items-end justify-between gap-2.5 rounded-md border border-separator bg-surface-secondary p-3">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span className="text-xs font-semibold text-foreground">添加内容块：</span>
                        <Button
                          type="button"
                          size="sm"
                          variant="outline"
                          onPress={() => {
                            handleAddBlock(ReportBlockBlockType.text)
                          }}
                        >
                          <Type className="size-3.5" aria-hidden="true" />
                          <span>富文本</span>
                        </Button>
                        <Button
                          type="button"
                          size="sm"
                          variant="outline"
                          data-testid="add-report-image-block-btn"
                          onPress={() => {
                            handleAddBlock(ReportBlockBlockType.image)
                          }}
                        >
                          <ImageIcon className="size-3.5" aria-hidden="true" />
                          <span>受控图片</span>
                        </Button>
                        <Button
                          type="button"
                          size="sm"
                          variant="outline"
                          onPress={() => {
                            handleAddBlock(ReportBlockBlockType.canvas_chart)
                          }}
                        >
                          <BarChart3 className="size-3.5" aria-hidden="true" />
                          <span>画布图表</span>
                        </Button>
                        <Button
                          type="button"
                          size="sm"
                          variant="outline"
                          onPress={() => {
                            handleAddBlock(ReportBlockBlockType.canvas_table)
                          }}
                        >
                          <Table2 className="size-3.5" aria-hidden="true" />
                          <span>画布表格</span>
                        </Button>
                        <Button
                          type="button"
                          size="sm"
                          variant="outline"
                          onPress={() => {
                            handleAddBlock(ReportBlockBlockType.canvas_metric)
                          }}
                        >
                          <Gauge className="size-3.5" aria-hidden="true" />
                          <span>画布指标</span>
                        </Button>
                        <Button
                          type="button"
                          size="sm"
                          variant="outline"
                          onPress={() => {
                            handleAddBlock(ReportBlockBlockType.ai_conclusion)
                          }}
                        >
                          <Sparkles className="size-3.5" aria-hidden="true" />
                          <span>AI 结论</span>
                        </Button>
                      </div>

                      <div className="w-full sm:w-64">
                        <ProSelect
                          label="当前报告模式"
                          size="sm"
                          value={displayedMode}
                          options={REPORT_MODE_OPTIONS}
                          onChange={(val) => {
                            updateDraft((prev) => ({
                              ...prev,
                              mode: val as AnalysisReportMode,
                            }))
                          }}
                        />
                      </div>
                    </div>
                  ) : null}

                  {displayedBlocks.length === 0 ? (
                    <div className="rounded-md border border-dashed border-separator bg-surface-secondary p-8 text-center text-xs text-muted">
                      当前报告还没有任何内容块，请点击上方按钮添加富文本、画布数据块或 AI 结论块。
                    </div>
                  ) : (
                    <div className="flex flex-col gap-3">
                      {displayedBlocks.map((block, index) => {
                        const selectedCanvas = canvases.find((c) => c.id === block.canvas_id)
                        const nodeOptions = getCanvasNodeOptions(selectedCanvas)
                        const chartType = resolveChartTypeFromConfig(block.chart_config, 'bar')

                        return (
                          <div
                            key={block.block_id}
                            data-testid={`editor-block-${block.block_id}`}
                            className="flex flex-col gap-3 rounded-md border border-separator bg-surface p-3.5"
                          >
                            <div className="flex flex-wrap items-center justify-between gap-2 border-b border-separator pb-2">
                              <div className="flex flex-wrap items-center gap-2">
                                <span className="font-mono text-xs font-semibold text-muted tabular-nums">
                                  #{index + 1}
                                </span>
                                <ProChip tone="accent">{REPORT_BLOCK_TYPE_LABELS[block.block_type]}</ProChip>
                                {block.block_type === ReportBlockBlockType.ai_conclusion &&
                                block.conclusion_category ? (
                                  <ProChip tone={CONCLUSION_CATEGORY_TONES[block.conclusion_category]}>
                                    {CONCLUSION_CATEGORY_LABELS[block.conclusion_category]}
                                  </ProChip>
                                ) : null}
                                <span className="font-mono text-[11px] text-muted">{block.block_id}</span>
                              </div>

                              {activeReport.can_edit && activeReport.can_reshare ? (
                                <Button
                                  type="button"
                                  size="sm"
                                  variant="outline"
                                  data-testid="open-save-as-template-btn"
                                  onPress={() => {
                                    setSaveAsTemplateOpen(true)
                                  }}
                                >
                                  <BookTemplate className="size-3.5" aria-hidden="true" />
                                  <span>存为模板</span>
                                </Button>
                              ) : null}

                              {activeReport.can_edit ? (
                                <div className="flex items-center gap-1">
                                  <Button
                                    type="button"
                                    isIconOnly
                                    size="sm"
                                    variant="ghost"
                                    aria-label={`上移第 ${String(index + 1)} 块`}
                                    isDisabled={index === 0}
                                    onPress={() => {
                                      handleMoveBlock(index, -1)
                                    }}
                                  >
                                    <ArrowUp className="size-3.5" aria-hidden="true" />
                                  </Button>
                                  <Button
                                    type="button"
                                    isIconOnly
                                    size="sm"
                                    variant="ghost"
                                    aria-label={`下移第 ${String(index + 1)} 块`}
                                    isDisabled={index === displayedBlocks.length - 1}
                                    onPress={() => {
                                      handleMoveBlock(index, 1)
                                    }}
                                  >
                                    <ArrowDown className="size-3.5" aria-hidden="true" />
                                  </Button>
                                  <Button
                                    type="button"
                                    isIconOnly
                                    size="sm"
                                    variant="ghost"
                                    aria-label={`删除第 ${String(index + 1)} 块`}
                                    className="text-danger"
                                    onPress={() => {
                                      handleDeleteBlock(block.block_id)
                                    }}
                                  >
                                    <Trash2 className="size-3.5" aria-hidden="true" />
                                  </Button>
                                </div>
                              ) : null}
                            </div>

                            <TextField
                              value={block.title ?? ''}
                              isDisabled={!activeReport.can_edit}
                              onChange={(val) => {
                                handleUpdateBlock(block.block_id, { title: val })
                              }}
                            >
                              <Label>块标题</Label>
                              <Input placeholder="输入该内容块的小节标题" maxLength={120} />
                            </TextField>

                            {block.block_type === ReportBlockBlockType.text ? (
                              <div className="flex flex-col gap-1">
                                <span className="text-xs font-medium text-foreground">
                                  正文内容（富文本 · 支持受控插图）
                                </span>
                                <ReportRichTextEditor
                                  value={block.content ?? ''}
                                  isDisabled={!activeReport.can_edit}
                                  ariaLabel={`${block.title ?? '富文本块'}内容编辑器`}
                                  fetchAsset={fetchEditorOrLiveReportAsset}
                                  onUploadImage={activeReport.can_edit ? handleUploadControlledImage : undefined}
                                  onChange={(nextHtml) => {
                                    handleUpdateBlock(block.block_id, { content: nextHtml })
                                  }}
                                />
                              </div>
                            ) : block.block_type === ReportBlockBlockType.image ? (
                              <div data-testid={`image-block-editor-${block.block_id}`} className="flex flex-col gap-3">
                                <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-separator bg-surface-secondary px-3 py-2 text-xs">
                                  <span className="text-muted">
                                    仅允许上传受控图片（PNG/JPG/WEBP/GIF），静态封版时自动冻结并受实时权限复核保护。
                                  </span>
                                  {activeReport.can_edit ? (
                                    <FileTrigger
                                      acceptedFileTypes={['image/png', 'image/jpeg', 'image/webp', 'image/gif']}
                                      onSelect={(fileList) => {
                                        const file = fileList?.[0]
                                        if (!file) return
                                        setUploadingBlockImageId(block.block_id)
                                        setFeedback(null)
                                        void handleUploadControlledImage(file)
                                          .then((uploaded) => {
                                            if (uploaded) {
                                              handleUpdateBlock(block.block_id, {
                                                image_file_id: uploaded.fileId,
                                                image_alt: block.image_alt?.trim() || uploaded.alt,
                                              })
                                            }
                                          })
                                          .catch((err: unknown) => {
                                            setFeedback({
                                              tone: 'danger',
                                              message: err instanceof Error ? err.message : '上传受控图片失败',
                                            })
                                          })
                                          .finally(() => {
                                            setUploadingBlockImageId(null)
                                          })
                                      }}
                                    >
                                      <Button
                                        type="button"
                                        size="sm"
                                        variant="outline"
                                        data-testid={`upload-image-block-btn-${block.block_id}`}
                                        isPending={uploadingBlockImageId === block.block_id}
                                      >
                                        <ImagePlus className="size-3.5" aria-hidden="true" />
                                        <span>
                                          {uploadingBlockImageId === block.block_id
                                            ? '正在上传…'
                                            : block.image_file_id
                                              ? '更换受控图片'
                                              : '上传受控图片'}
                                        </span>
                                      </Button>
                                    </FileTrigger>
                                  ) : null}
                                </div>

                                <AuthenticatedImageFigure
                                  fileId={block.image_file_id}
                                  alt={block.image_alt || block.title}
                                  caption={block.image_caption}
                                  fetchAsset={fetchEditorOrLiveReportAsset}
                                  testId={`editor-image-preview-${block.block_id}`}
                                />

                                <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
                                  <TextField
                                    isDisabled={!activeReport.can_edit}
                                    value={block.image_alt ?? ''}
                                    onChange={(val) => {
                                      handleUpdateBlock(block.block_id, { image_alt: val })
                                    }}
                                  >
                                    <Label>图片替代文本（无障碍说明）</Label>
                                    <Input placeholder="简述图片关键信息" maxLength={200} />
                                  </TextField>

                                  <TextField
                                    isDisabled={!activeReport.can_edit}
                                    value={block.image_caption ?? ''}
                                    onChange={(val) => {
                                      handleUpdateBlock(block.block_id, { image_caption: val })
                                    }}
                                  >
                                    <Label>图注说明（可选）</Label>
                                    <Input placeholder="例如：图 1 · 华东大区季度趋势截图" maxLength={200} />
                                  </TextField>
                                </div>
                              </div>
                            ) : block.block_type === ReportBlockBlockType.ai_conclusion ? (
                              <div className="flex flex-col gap-3">
                                <div className="rounded-md border border-separator bg-surface-secondary px-3 py-2 text-xs text-muted">
                                  事实、统计发现或标题/正文含数值断言的结论必须绑定画布节点作为同次运行参考依据；不含数值的纯定性假设/建议/局限性可不绑定，但展示与封版时将隔离标明「人工手填未绑定计算依据」。
                                </div>
                                <ProSelect
                                  label="结论分类徽章（必选）"
                                  required
                                  disabled={!activeReport.can_edit}
                                  value={block.conclusion_category ?? ''}
                                  options={CONCLUSION_CATEGORY_OPTIONS}
                                  onChange={(val) => {
                                    handleUpdateBlock(block.block_id, {
                                      conclusion_category: val as NonNullable<ReportBlockConclusionCategory>,
                                    })
                                  }}
                                />
                                <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
                                  <ProSelect
                                    label="绑定参考依据画布"
                                    disabled={!activeReport.can_edit}
                                    value={block.canvas_id ?? ''}
                                    options={canvasOptions}
                                    placeholder="选择参考依据画布（纯定性可留空）"
                                    emptyText="暂无可见画布"
                                    onChange={(nextCid) => {
                                      const nextCanvas = canvases.find((c) => c.id === nextCid)
                                      handleUpdateBlock(block.block_id, {
                                        canvas_id: nextCid || null,
                                        node_id: nextCid ? getDefaultCanvasNodeId(nextCanvas) || null : null,
                                        parameters: {},
                                      })
                                    }}
                                  />
                                  {block.canvas_id ? (
                                    nodeOptions.length > 0 ? (
                                      <ProSelect
                                        label="参考依据节点"
                                        required
                                        disabled={!activeReport.can_edit}
                                        value={block.node_id ?? ''}
                                        options={nodeOptions}
                                        onChange={(nextNode) => {
                                          handleUpdateBlock(block.block_id, { node_id: nextNode || null })
                                        }}
                                      />
                                    ) : (
                                      <TextField
                                        isRequired
                                        isDisabled={!activeReport.can_edit}
                                        value={block.node_id ?? ''}
                                        onChange={(nextNode) => {
                                          handleUpdateBlock(block.block_id, { node_id: nextNode || null })
                                        }}
                                      >
                                        <Label>参考依据节点 ID</Label>
                                        <Input placeholder="如 agg_region" className="font-mono" />
                                      </TextField>
                                    )
                                  ) : null}
                                  {block.canvas_id ? (
                                    <ProSelect
                                      label="依据输出端口（port）"
                                      disabled={!activeReport.can_edit}
                                      value={block.port ?? 'output'}
                                      options={COMMON_PORT_OPTIONS}
                                      onChange={(nextPort) => {
                                        handleUpdateBlock(block.block_id, { port: nextPort || 'output' })
                                      }}
                                    />
                                  ) : null}
                                  {block.canvas_id && activeReport.can_edit ? (
                                    <div className="flex items-end">
                                      <Button
                                        type="button"
                                        size="sm"
                                        variant="outline"
                                        onPress={() => {
                                          handleUpdateBlock(block.block_id, {
                                            canvas_id: null,
                                            node_id: null,
                                            parameters: {},
                                          })
                                        }}
                                      >
                                        清除画布绑定
                                      </Button>
                                    </div>
                                  ) : null}
                                </div>
                                <TextField
                                  isRequired
                                  isDisabled={!activeReport.can_edit}
                                  value={block.content ?? ''}
                                  onChange={(val) => {
                                    handleUpdateBlock(block.block_id, { content: val })
                                  }}
                                >
                                  <Label>结论正文</Label>
                                  <TextArea
                                    rows={3}
                                    placeholder="清晰陈述基于数据复核得出的分析结论…"
                                    maxLength={10000}
                                  />
                                </TextField>
                                <TextField
                                  isDisabled={!activeReport.can_edit}
                                  value={block.evidence_note ?? ''}
                                  onChange={(val) => {
                                    handleUpdateBlock(block.block_id, { evidence_note: val })
                                  }}
                                >
                                  <Label>口径与依据说明（evidence_note）</Label>
                                  <Input
                                    placeholder="例如：基于华东市场画布 v3 汇总节点，样本覆盖 2026 年 1–11 月"
                                    maxLength={500}
                                  />
                                </TextField>
                              </div>
                            ) : (
                              <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
                                <ProSelect
                                  label="绑定已保存画布"
                                  required
                                  disabled={!activeReport.can_edit}
                                  value={block.canvas_id ?? ''}
                                  options={canvasOptions}
                                  emptyText="暂无可见画布"
                                  onChange={(nextCid) => {
                                    const nextCanvas = canvases.find((c) => c.id === nextCid)
                                    handleUpdateBlock(block.block_id, {
                                      canvas_id: nextCid || null,
                                      node_id: getDefaultCanvasNodeId(nextCanvas) || null,
                                    })
                                  }}
                                />

                                {nodeOptions.length > 0 ? (
                                  <ProSelect
                                    label="目标节点"
                                    required
                                    disabled={!activeReport.can_edit}
                                    value={block.node_id ?? ''}
                                    options={nodeOptions}
                                    onChange={(nextNode) => {
                                      handleUpdateBlock(block.block_id, { node_id: nextNode || null })
                                    }}
                                  />
                                ) : (
                                  <TextField
                                    isRequired
                                    isDisabled={!activeReport.can_edit}
                                    value={block.node_id ?? ''}
                                    onChange={(nextNode) => {
                                      handleUpdateBlock(block.block_id, { node_id: nextNode || null })
                                    }}
                                  >
                                    <Label>目标节点 ID</Label>
                                    <Input placeholder="如 agg_region" className="font-mono" />
                                  </TextField>
                                )}

                                <ProSelect
                                  label="输出端口（port）"
                                  disabled={!activeReport.can_edit}
                                  value={block.port ?? 'output'}
                                  options={COMMON_PORT_OPTIONS}
                                  onChange={(nextPort) => {
                                    handleUpdateBlock(block.block_id, { port: nextPort || 'output' })
                                  }}
                                />

                                {block.block_type === ReportBlockBlockType.canvas_chart ? (
                                  <ProSelect
                                    label="图表类型"
                                    disabled={!activeReport.can_edit}
                                    value={chartType}
                                    options={REPORT_CHART_TYPE_OPTIONS}
                                    onChange={(nextType) => {
                                      handleUpdateBlock(block.block_id, {
                                        chart_config: {
                                          ...(block.chart_config ?? {}),
                                          chart_type: nextType,
                                        },
                                      })
                                    }}
                                  />
                                ) : block.block_type === ReportBlockBlockType.canvas_metric ? (
                                  <TextField
                                    isDisabled={!activeReport.can_edit}
                                    value={block.metric_column ?? ''}
                                    onChange={(val) => {
                                      handleUpdateBlock(block.block_id, { metric_column: val || null })
                                    }}
                                  >
                                    <Label>核心指标列名（可选）</Label>
                                    <Input placeholder="留空默认取首数值列" className="font-mono" />
                                  </TextField>
                                ) : null}
                              </div>
                            )}

                            {selectedCanvas?.parameters && selectedCanvas.parameters.length > 0 ? (
                              <div className="flex flex-col gap-2 rounded-md border border-separator bg-surface-secondary p-2.5">
                                <span className="text-[11px] font-semibold text-foreground">
                                  块级参数配置（{selectedCanvas.name}）
                                </span>
                                <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                                  {selectedCanvas.parameters.map((param) => {
                                    const isConflicting = reportParamSchema.conflictingNames.has(param.name)
                                    const rawVal = formatParameterScalarInput(block.parameters?.[param.name])
                                    return (
                                      <TextField
                                        key={param.name}
                                        isRequired={isConflicting}
                                        isDisabled={!activeReport.can_edit}
                                        value={rawVal}
                                        onChange={(val) => {
                                          if (!val.trim()) {
                                            const rest = Object.fromEntries(
                                              Object.entries(block.parameters ?? {}).filter(([k]) => k !== param.name),
                                            )
                                            handleUpdateBlock(block.block_id, { parameters: rest })
                                            return
                                          }
                                          const nextParams = { ...(block.parameters ?? {}) }
                                          if (param.kind === 'number') {
                                            const num = Number(val)
                                            nextParams[param.name] = Number.isFinite(num) ? num : val
                                          } else {
                                            nextParams[param.name] = val
                                          }
                                          handleUpdateBlock(block.block_id, { parameters: nextParams })
                                        }}
                                      >
                                        <Label>
                                          {param.name}（{PARAMETER_KIND_LABELS[param.kind]}
                                          {isConflicting ? '·跨画布冲突·须单独填写' : '·可选默认'}）
                                        </Label>
                                        <Input
                                          inputMode={param.kind === 'number' ? 'decimal' : undefined}
                                          placeholder={
                                            isConflicting
                                              ? `必填：按${PARAMETER_KIND_LABELS[param.kind]}填写`
                                              : '留空使用报告顶部运行参数'
                                          }
                                        />
                                      </TextField>
                                    )
                                  })}
                                </div>
                              </div>
                            ) : null}
                          </div>
                        )
                      })}
                    </div>
                  )}

                  {activeReport.can_edit && hasUnsavedDraft ? (
                    <div className="flex items-center justify-end gap-2 border-t border-separator pt-3">
                      <Button
                        type="button"
                        variant="outline"
                        isDisabled={updateMutation.isPending}
                        onPress={() => {
                          setDraftEdits(null)
                        }}
                      >
                        放弃修改
                      </Button>
                      <Button
                        type="button"
                        variant="primary"
                        isPending={updateMutation.isPending}
                        onPress={() => {
                          handleSaveReportDraft()
                        }}
                      >
                        <Save className="size-3.5" aria-hidden="true" />
                        <span>保存报告定义</span>
                      </Button>
                    </div>
                  ) : null}
                </Tabs.Panel>

                {/* Tab 2: 动态实时预览 */}
                <Tabs.Panel id="live" className="flex flex-col gap-3 pt-3">
                  <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-accent-border bg-accent-soft px-3 py-2 text-xs text-accent-soft-foreground">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="font-semibold">动态实时渲染视图</span>
                      {activeLiveRender ? (
                        <span className="tabular-nums">最近刷新：{formatDateTime(activeLiveRender.rendered_at)}</span>
                      ) : (
                        <span>点击「实时刷新」按当前权限即时计算全部画布数据块</span>
                      )}
                    </div>
                    <Button
                      type="button"
                      size="sm"
                      variant="primary"
                      isPending={renderDynamicMutation.isPending}
                      onPress={handleRenderDynamic}
                    >
                      <RefreshCw className="size-3.5" aria-hidden="true" />
                      <span>实时刷新</span>
                    </Button>
                  </div>

                  {renderDynamicMutation.isPending ? (
                    <div className="flex flex-col gap-3">
                      <Skeleton className="h-32 w-full rounded-md" />
                      <Skeleton className="h-44 w-full rounded-md" />
                    </div>
                  ) : activeLiveRender ? (
                    <div className="flex flex-col gap-3">
                      <ReportBrandBanner
                        brandStyle={activeLiveRender.brand_style}
                        fetchLogoAsset={fetchBrandLogoForLive}
                        testId="live-report-brand-banner"
                      />
                      {activeLiveRender.blocks.map((block) => (
                        <RenderedBlockCard
                          key={block.block_id}
                          block={block}
                          onOpenCanvas={onOpenCanvas}
                          fetchAsset={fetchEditorOrLiveReportAsset}
                        />
                      ))}
                      <ReportBrandFooter brandStyle={activeLiveRender.brand_style} testId="live-report-brand-footer" />
                    </div>
                  ) : (
                    <div
                      role="status"
                      className="rounded-md border border-dashed border-separator bg-surface-secondary p-8 text-center text-xs text-muted"
                    >
                      尚未执行实时渲染，点击上方「实时刷新」加载各内容块的最新图表、表格与指标数据。
                    </div>
                  )}
                </Tabs.Panel>

                {/* Tab 3: 静态快照历史版本切换与后端多格式导出 */}
                <Tabs.Panel id="snapshots" className="flex flex-col gap-3 pt-3">
                  {snapshotsQuery.isPending ? (
                    <Skeleton className="h-28 w-full rounded-md" />
                  ) : snapshots.length === 0 ? (
                    <div
                      role="status"
                      className="flex flex-col items-center gap-2 rounded-md border border-dashed border-separator bg-surface-secondary p-8 text-center"
                    >
                      <ShieldCheck className="size-7 text-muted" aria-hidden="true" />
                      <p className="text-sm font-medium text-foreground">暂无已封版发布的静态快照</p>
                      <p className="text-xs text-muted">
                        将报告切换为「静态报告」模式并保存后，点击「封版发布」即可冻结不可变快照与导出文件。
                      </p>
                    </div>
                  ) : (
                    <>
                      {/* 快照版本切换器 */}
                      <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-separator bg-surface-secondary p-3">
                        <div className="flex flex-wrap items-center gap-1.5">
                          <span className="text-xs font-medium text-muted">历史封版版本：</span>
                          {snapshots.map((snap) => {
                            const isSelected = snap.publish_version === effectiveSnapshotVersion
                            return (
                              <Button
                                key={snap.id}
                                type="button"
                                size="sm"
                                variant={isSelected ? 'primary' : 'outline'}
                                aria-pressed={isSelected}
                                className="tabular-nums"
                                onPress={() => {
                                  setSelectedSnapshotVersion(snap.publish_version)
                                }}
                              >
                                v{snap.publish_version}
                              </Button>
                            )
                          })}
                        </div>

                        {/* 后端认证流式多格式导出按钮 */}
                        <div className="flex flex-wrap items-center gap-1.5">
                          {EXPORT_FORMAT_META.map((item) => (
                            <Button
                              key={item.format}
                              type="button"
                              size="sm"
                              variant="outline"
                              isPending={exportingFormat === item.format}
                              isDisabled={
                                effectiveSnapshotVersion === null ||
                                activeReport.can_export === false ||
                                snapshotDetailQuery.isError ||
                                (exportingFormat !== null && exportingFormat !== item.format)
                              }
                              onPress={() => {
                                void handleExportSnapshot(item.format, item.extension)
                              }}
                            >
                              <Download className="size-3.5" aria-hidden="true" />
                              <span>{item.label}</span>
                            </Button>
                          ))}
                        </div>
                      </div>

                      {snapshotDetailQuery.isPending ? (
                        <Skeleton className="h-44 w-full rounded-md" />
                      ) : snapshotDetailQuery.isError ? (
                        <div
                          role="alert"
                          data-testid="snapshot-access-denied"
                          className="flex flex-col items-center gap-2 rounded-md border border-danger-border bg-danger-soft p-6 text-center"
                        >
                          <Lock className="size-6 text-danger-soft-foreground" aria-hidden="true" />
                          <p className="text-sm font-semibold text-danger-soft-foreground">
                            {isPermissionDeniedError(snapshotDetailQuery.error)
                              ? '实时权限复核未通过，无法查看该静态快照'
                              : formatDeliverableError(snapshotDetailQuery.error, '加载静态报告快照失败')}
                          </p>
                          <p className="max-w-md text-xs text-danger-soft-foreground">
                            静态快照在每次查看和导出时均会按您当前最新数据权限与范围逐源复核。
                          </p>
                        </div>
                      ) : snapshotDetail ? (
                        <div className="flex flex-col gap-3">
                          {/* 不可变封版凭证卡片 */}
                          <div
                            data-testid="snapshot-verification-card"
                            className="flex flex-col gap-2.5 rounded-md border border-success-border bg-success-soft p-3.5"
                          >
                            <div className="flex flex-wrap items-center justify-between gap-2">
                              <div className="flex flex-wrap items-center gap-2">
                                <ProChip tone="success">
                                  <ShieldCheck className="me-1 inline size-3" aria-hidden="true" />
                                  源数据变更不漂移
                                </ProChip>
                                <span className="text-sm font-semibold text-foreground tabular-nums">
                                  不可变封版快照 v{snapshotDetail.publish_version}
                                </span>
                              </div>
                              <span className="text-xs text-muted tabular-nums">
                                发布于 {formatDateTime(snapshotDetail.published_at)}
                              </span>
                            </div>

                            <div className="grid grid-cols-1 gap-1.5 text-xs text-foreground sm:grid-cols-2">
                              <div>
                                <span className="text-muted">发布说明：</span>
                                <span>{snapshotDetail.publish_note || '未填写发布说明'}</span>
                              </div>
                              <div className="truncate font-mono" title={snapshotDetail.snapshot_sha256}>
                                <span className="font-sans text-muted">SHA-256 校验指纹：</span>
                                <span>{snapshotDetail.snapshot_sha256}</span>
                              </div>
                            </div>

                            {parsedEvidence.canvases.length > 0 ||
                            parsedEvidence.sources.length > 0 ||
                            parsedEvidence.ruleSets.length > 0 ? (
                              <div className="flex flex-col gap-1.5 border-t border-success-border pt-2 text-xs">
                                <span className="font-medium text-foreground">冻结来源版本证据：</span>
                                <div className="flex flex-wrap gap-1.5">
                                  {parsedEvidence.canvases.map((c) => (
                                    <ProChip key={`canvas-${c.canvasId}`} tone="default">
                                      画布：{c.name} v{c.version}
                                    </ProChip>
                                  ))}
                                  {parsedEvidence.sources.map((s) => (
                                    <ProChip key={`ds-${s.datasetId}-${s.datasetVersion}`} tone="default">
                                      数据源：{s.datasetName} v{s.datasetVersion}
                                      {s.inputVersion ? `（输入 v${s.inputVersion}）` : ''}
                                    </ProChip>
                                  ))}
                                  {parsedEvidence.ruleSets.map((r) => (
                                    <ProChip key={`rule-${r.ruleSetId}`} tone="accent">
                                      规则集：{r.name} v{r.versionNo}
                                    </ProChip>
                                  ))}
                                </div>
                              </div>
                            ) : null}
                          </div>

                          {/* 冻结品牌页眉与内容块 */}
                          <ReportBrandBanner
                            brandStyle={snapshotDetail.brand_style}
                            fetchLogoAsset={fetchSnapshotAsset}
                            testId="snapshot-report-brand-banner"
                          />
                          <div className="flex flex-col gap-3">
                            {(snapshotDetail.frozen_blocks ?? []).map((block) => (
                              <RenderedBlockCard
                                key={block.block_id}
                                block={block}
                                onOpenCanvas={onOpenCanvas}
                                fetchAsset={fetchSnapshotAsset}
                              />
                            ))}
                          </div>
                          <ReportBrandFooter
                            brandStyle={snapshotDetail.brand_style}
                            testId="snapshot-report-brand-footer"
                          />
                        </div>
                      ) : null}
                    </>
                  )}
                </Tabs.Panel>
              </Tabs>
            </>
          )}
        </Card>
      </div>

      {/* 报告模板库弹窗 */}
      <ReportTemplatesLibraryModal
        isOpen={templatesModalOpen}
        projects={projects}
        projectMap={projectMap}
        canCreateReport={canCreate}
        tenantId={tenantId}
        onClose={() => {
          setTemplatesModalOpen(false)
        }}
        onCreatedReport={(created) => {
          setTemplatesModalOpen(false)
          setSelectedReportId(created.id)
          setDraftEdits(null)
          setLiveRenderResult(null)
          setSelectedSnapshotVersion(null)
          setActiveTab('editor')
          setFeedback({ tone: 'success', message: `已基于模板新建分析报告「${created.title}」` })
          void invalidateReports(created.id)
        }}
      />

      {/* 保存当前报告为可复用模板弹窗 */}
      <SaveReportAsTemplateModal
        isOpen={saveAsTemplateOpen}
        report={activeReport}
        projectMap={projectMap}
        tenantId={tenantId}
        onClose={() => {
          setSaveAsTemplateOpen(false)
        }}
        onSaved={(tpl) => {
          setSaveAsTemplateOpen(false)
          setFeedback({ tone: 'success', message: `已保存可复用报告模板「${tpl.name}」` })
        }}
      />

      {/* 租户报告品牌样式配置弹窗 */}
      <ReportBrandSettingsModal
        isOpen={brandModalOpen}
        tenantId={tenantId}
        onClose={() => {
          setBrandModalOpen(false)
        }}
        onUpdated={() => {
          setFeedback({ tone: 'success', message: '已保存租户报告品牌样式配置' })
        }}
      />

      {/* 新建 / 编辑报告信息弹窗 */}
      {metaModal ? (
        <ReportMetaModal
          key={`${metaModal.mode}-${metaModal.target?.id ?? 'new'}-${String(metaModal.target?.version ?? 0)}`}
          mode={metaModal.mode}
          isOpen
          initialReport={metaModal.target}
          projects={projects}
          isSubmitting={createMutation.isPending || updateMutation.isPending}
          submitError={metaModalError}
          onClose={() => {
            setMetaModal(null)
          }}
          onSubmitCreate={handleCreateReport}
          onSubmitEdit={handleEditReportMeta}
        />
      ) : null}

      {/* 静态报告封版发布弹窗 */}
      {publishModalOpen && activeReport ? (
        <ReportPublishModal
          key={`publish-${activeReport.id}-${String(activeReport.version)}`}
          isOpen
          report={activeReport}
          parameterSummary={(() => {
            const resolved = resolveRuntimeParameters()
            return resolved.ok ? Object.entries(resolved.values).map(([name, value]) => ({ name, value })) : undefined
          })()}
          isSubmitting={publishStaticMutation.isPending}
          submitError={
            publishStaticMutation.error
              ? formatDeliverableError(publishStaticMutation.error, '封版发布静态快照失败')
              : null
          }
          onClose={() => {
            setPublishModalOpen(false)
          }}
          onConfirmPublish={handleConfirmPublishStatic}
        />
      ) : null}

      {/* 成果审核弹窗（按需懒加载） */}
      {reviewDrawerOpen && activeReport ? (
        <Suspense fallback={null}>
          <DeliverableReviewsDrawer
            isOpen
            targetKind="report"
            targetId={activeReport.id}
            targetTitle={activeReport.title}
            canSubmit={activeReport.can_edit}
            onClose={() => {
              setReviewDrawerOpen(false)
            }}
          />
        </Suspense>
      ) : null}

      {/* 报告细粒度内部分享弹窗（按需懒加载） */}
      {internalShareModalOpen && activeReport ? (
        <Suspense fallback={null}>
          <InternalShareModal
            isOpen
            assetType="report"
            assetId={activeReport.id}
            assetName={activeReport.title}
            onClose={() => {
              setInternalShareModalOpen(false)
            }}
            onSaved={() => {
              setFeedback({ tone: 'success', message: `已更新报告「${activeReport.title}」的内部分享配置` })
              void invalidateReports(activeReport.id)
            }}
          />
        </Suspense>
      ) : null}

      {/* 静态报告快照外部只读分享与受控嵌入弹窗（按需懒加载） */}
      {shareModalOpen && activeReport && effectiveSnapshotVersion !== null ? (
        <Suspense fallback={null}>
          <ExternalShareModal
            isOpen
            targetKind="report_snapshot"
            targetId={activeReport.id}
            targetTitle={activeReport.title}
            targetVersion={effectiveSnapshotVersion}
            onClose={() => {
              setShareModalOpen(false)
            }}
          />
        </Suspense>
      ) : null}

      {/* 删除报告居中确认弹窗 */}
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
              <AlertDialog.Heading>确认删除协作分析报告？</AlertDialog.Heading>
            </AlertDialog.Header>
            <AlertDialog.Body className="flex flex-col gap-2">
              <p className="text-sm text-foreground">
                即将删除分析报告 <strong>{deleteTarget?.title}</strong> 及其关联快照记录，此操作不可恢复。
              </p>
              {deleteMutation.isError ? (
                <Alert status="danger">
                  <Alert.Indicator />
                  <Alert.Content>
                    <Alert.Title>{formatDeliverableError(deleteMutation.error, '删除报告失败')}</Alert.Title>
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
