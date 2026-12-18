/**
 * 后端可复核表格导出弹窗（P1-10 / #317，ADR 0004 & ADR 0024 第六节）。
 *
 * 严禁在浏览器端自行生成 CSV/Excel 文件：所有导出均由后端按实时权限全量计算、生成并计配额，
 * 下载前强制执行二次复核，并支持授权用户从源数据重算比对一致性。
 */

import { Alert, Button, Chip, Modal, Spinner } from '@heroui/react'
import { CheckCircle2, Download, FileSpreadsheet, RefreshCw, ShieldAlert, ShieldCheck } from 'lucide-react'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'

import {
  ErrorCode,
  type AnalysisExportCreate,
  type AnalysisExportFormat,
  type AnalysisExportItem,
  type AnalysisExportList,
  type AnalysisExportSourceEvidenceKind,
  type AnalysisExportVerifyResponse,
  type AnalysisExportVerifyResponseStatus,
  type DatasetRowScopeMode,
  type ListAnalysisExportsParams,
  type Plan,
  type RunParameters,
} from '@/api/generated/model'
import {
  createAnalysisExport as createAnalysisExportRaw,
  downloadAnalysisExport as downloadAnalysisExportRaw,
  listAnalysisExports as listAnalysisExportsRaw,
  verifyAnalysisExport as verifyAnalysisExportRaw,
} from '@/api/generated/react-query/analysis/analysis'
import { ProSelect, type ProSelectOption } from '@/components/common/ProSelect'
import { formatRunParametersSummary, safeAncestors } from '@/features/canvas/model'
import { ApiError, isGloballyHandledClientError } from '@/lib/api-client'
import { parseContentDispositionFileName, triggerBrowserBlobDownload } from '@/lib/download'
import { EMPTY_DISPLAY, formatBytes, formatDateTime, formatNumber } from '@/lib/format'

export interface AnalysisExportDownloadPayload {
  blob: Blob
  fileName: string | null
}

export interface AnalysisExportApi {
  createExport: (
    canvasId: string,
    payload: AnalysisExportCreate,
    options?: { signal?: AbortSignal },
  ) => Promise<AnalysisExportItem>
  listExports: (params?: ListAnalysisExportsParams, options?: { signal?: AbortSignal }) => Promise<AnalysisExportList>
  downloadExport: (exportId: string, options?: { signal?: AbortSignal }) => Promise<AnalysisExportDownloadPayload>
  verifyExport: (exportId: string, options?: { signal?: AbortSignal }) => Promise<AnalysisExportVerifyResponse>
}

const DEFAULT_ANALYSIS_EXPORT_API: AnalysisExportApi = {
  createExport: async (canvasId, payload, options) => {
    const res = await createAnalysisExportRaw(canvasId, payload, { signal: options?.signal })
    if (res.status !== 200) throw new Error('生成导出失败')
    return res.data
  },
  listExports: async (params, options) => {
    const res = await listAnalysisExportsRaw(params, { signal: options?.signal })
    if (res.status !== 200) throw new Error('加载导出记录失败')
    return res.data
  },
  downloadExport: async (exportId, options) => {
    const res = await downloadAnalysisExportRaw(exportId, { signal: options?.signal })
    if (res.status !== 200) throw new Error('下载导出失败')
    return {
      blob: res.data instanceof Blob ? res.data : new Blob([String(res.data)]),
      fileName: parseContentDispositionFileName(res.headers.get('content-disposition')),
    }
  },
  verifyExport: async (exportId, options) => {
    const res = await verifyAnalysisExportRaw(exportId, { signal: options?.signal })
    if (res.status !== 200) throw new Error('复核导出失败')
    return res.data
  },
}

export const EXPORT_FORMAT_LABELS: Readonly<Record<AnalysisExportFormat, string>> = {
  xlsx: 'Excel (.xlsx)',
  csv: 'CSV (.csv)',
  json: 'JSON (.json)',
  parquet: 'Parquet (.parquet)',
  html: 'HTML (.html)',
  md: 'Markdown (.md)',
  canvas_json: '画布定义 (.canvas.json)',
  svg: 'SVG 矢量图 (.svg)',
  png: 'PNG 高清图 (.png)',
  pdf: 'PDF 报告 (.pdf)',
  docx: 'Word 文档 (.docx)',
  pptx: 'PPT 演示 (.pptx)',
}

const VALID_EXPORT_FORMATS = new Set<string>(Object.keys(EXPORT_FORMAT_LABELS))

function isAnalysisExportFormat(value: string): value is AnalysisExportFormat {
  return VALID_EXPORT_FORMATS.has(value)
}

export const FORMAT_OPTIONS: readonly ProSelectOption[] = [
  {
    value: 'xlsx',
    label: 'Excel 工作簿（.xlsx）',
    description: '含「分析结果」与「复核依据」双工作表，自动进行公式注入转义',
  },
  {
    value: 'csv',
    label: 'CSV 表格（.csv）',
    description: 'UTF-8（带 BOM）纯文本表格，自动进行公式注入转义',
  },
  {
    value: 'json',
    label: 'JSON 结构化数据（.json）',
    description: '包含列结构、结果行与复核依据的严格确定性 JSON 文档',
  },
  {
    value: 'parquet',
    label: 'Parquet 列式文件（.parquet）',
    description: 'Apache Parquet 二进制列式存储，适合大规模数据复算与交换',
  },
  {
    value: 'html',
    label: 'HTML 离线报告（.html）',
    description: '含水印、复核依据与严格转义表格的独立 HTML 文档',
  },
  {
    value: 'md',
    label: 'Markdown 文档（.md）',
    description: '含安全转义表格与复核依据摘要的纯文本 Markdown 文档',
  },
  {
    value: 'canvas_json',
    label: '画布定义快照（.canvas.json）',
    description: '仅导出规范化画布定义、参数与规则版本元数据，不含业务数据行',
  },
  {
    value: 'svg',
    label: 'SVG 矢量图（.svg）',
    description: '无损缩放矢量静态图，含水印、全量占比与结果摘要，适合印刷和二次排版',
  },
  {
    value: 'png',
    label: 'PNG 高清图（.png）',
    description: '高清中文静态图片，含水印与结果摘要，可直接插入汇报材料',
  },
  {
    value: 'pdf',
    label: 'PDF 正式报告（.pdf）',
    description: '适合归档与打印的 A4 正式报告，含页码、图表、水印与完整复核依据',
  },
  {
    value: 'docx',
    label: 'Word 可编辑文档（.docx）',
    description: '可直接编辑的 Word 文档，含页眉水印、页码、内嵌图表、数据摘要与复核依据',
  },
  {
    value: 'pptx',
    label: 'PPT 演示文稿（.pptx）',
    description: '16:9 可编辑演示文稿，含封面、每页页码、图表页、摘要表与复核依据页',
  },
] as const

const DATASET_KIND_LABELS: Readonly<Record<AnalysisExportSourceEvidenceKind, string>> = {
  file: '持久文件集',
  derived: '派生数据集',
  external: '外部数据表',
  employees: '员工授权视图',
  departments: '部门授权视图',
}

const ROW_SCOPE_LABELS: Readonly<Record<DatasetRowScopeMode, string>> = {
  all_rows: '全部数据',
  department_domain: '按部门域',
  business_key: '业务键限行',
  none: '无行级权限',
}

const VERIFY_STATUS_META: Readonly<
  Record<
    AnalysisExportVerifyResponseStatus,
    { label: string; chipColor: 'success' | 'warning' | 'danger'; alertStatus: 'success' | 'warning' | 'danger' }
  >
> = {
  verified: { label: '复核一致', chipColor: 'success', alertStatus: 'success' },
  data_changed: { label: '源数据已变化', chipColor: 'warning', alertStatus: 'warning' },
  scope_narrower: { label: '权限范围更窄', chipColor: 'warning', alertStatus: 'warning' },
  insufficient_permission: { label: '缺少核验权限', chipColor: 'danger', alertStatus: 'danger' },
  source_unavailable: { label: '来源数据集不可用', chipColor: 'danger', alertStatus: 'danger' },
  canvas_unavailable: { label: '画布已不可用', chipColor: 'danger', alertStatus: 'danger' },
}

export function detectTempExcelDependency(plan: Plan | null | undefined, nodeId: string): boolean {
  if (!plan || !nodeId) {
    return false
  }
  return safeAncestors(plan, nodeId).some((node) => node.type === 'excel')
}

function isAccessDeniedError(error: unknown): boolean {
  if (!(error instanceof ApiError)) {
    return false
  }
  return (
    error.code === ErrorCode.PERMISSION_DENIED ||
    error.code === ErrorCode.NOT_FOUND ||
    error.status === 403 ||
    error.status === 404
  )
}

function resolveActionErrorMessage(error: unknown, context: 'create' | 'list' | 'download' | 'verify'): string | null {
  if (isGloballyHandledClientError(error)) {
    return null
  }
  if (error instanceof ApiError) {
    switch (error.code) {
      case ErrorCode.AUTH_REQUIRED:
      case ErrorCode.AUTH_SESSION_REVOKED:
      case ErrorCode.AUTH_SESSION_STALE:
      case ErrorCode.PASSWORD_CHANGE_REQUIRED:
      case ErrorCode.TENANT_SELECTION_REQUIRED:
      case ErrorCode.TENANT_UNAVAILABLE:
      case ErrorCode.TENANT_MAINTENANCE:
      case ErrorCode.SYSTEM_MAINTENANCE:
        return null
      case ErrorCode.PERMISSION_DENIED:
        if (context === 'download') {
          return '二次复核未通过：当前权限已撤销或已降权，系统已拒绝交付该导出文件。'
        }
        if (context === 'verify') {
          return '当前账号缺少核验所需的数据源或画布权限，无法完成源数据重算复核。'
        }
        return '当前账号缺少该画布或依赖数据源的导出权限，请联系管理员授权。'
      case ErrorCode.EXPORT_STALE:
        return '二次复核未通过：来源数据集版本、字段策略或行级范围已变化，原导出文件已失效，请重新生成。'
      case ErrorCode.OBJECT_VERSION_CONFLICT:
        return '画布版本已更新，请先保存或刷新画布后再发起导出。'
      case ErrorCode.VALIDATION_FAILED:
        if (context === 'create') {
          return '当前节点不满足可复核持久导出条件（例如依赖未持久化临时表格或非正式结果节点），请先显式保存数据来源后再导出。'
        }
        return '请求参数未通过服务端校验，请刷新后重试。'
      case ErrorCode.EXPORT_ROW_LIMIT_EXCEEDED:
      case ErrorCode.ANALYSIS_LIMIT:
        return '导出结果行数超过单次上限，请先增加筛选或汇总条件后再导出。'
      case ErrorCode.PLAN_LIMIT_EXCEEDED:
        return '租户存储空间配额不足，无法保存新的导出文件，请联系管理员清理空间或调整套餐。'
      case ErrorCode.ANALYSIS_TIMEOUT:
        return '服务端全量计算超时，请缩小查询范围或稍后重试。'
      case ErrorCode.ANALYSIS_USER_BUSY:
      case ErrorCode.ANALYSIS_TENANT_BUSY:
        return '当前分析计算队列繁忙，请稍后再试。'
      case ErrorCode.ANALYSIS_ISOLATION:
        return '无法建立分析隔离执行环境，请联系管理员检查运行环境。'
      case ErrorCode.NOT_FOUND:
        return '目标导出记录、画布或依赖数据源不存在，或当前账号无权查看。'
      default:
        return '服务端导出处理失败，请稍后重试。'
    }
  }
  return '网络异常，请求未能完成，请重试。'
}

export interface ExportModalProps {
  isOpen: boolean
  onClose: () => void
  canvasId: string
  canvasName?: string
  canvasVersion: number
  nodeId: string
  nodeLabel?: string
  port?: string
  parameters?: RunParameters
  /** 目标节点依赖画布参数但当前端口缺少有效成功运行快照时阻断，避免沿用其他端口或失败运行的参数 */
  missingRunParameters?: boolean
  requiredParameterNames?: readonly string[]
  /** 可选传入当前画布图，用于在前端提前识别目标节点是否依赖零落盘临时 Excel 输入 */
  plan?: Plan | null
  /** 显式指定目标节点是否依赖未持久化临时表格输入（若传入则优先使用） */
  hasTempExcelDependency?: boolean
  /** 若当前画布有未保存草稿改动，提示用户先保存正式版本 */
  hasUnsavedChanges?: boolean
  /** 默认展开查看的既有导出记录（例如第二位分析师复核入口） */
  initialExport?: AnalysisExportItem | null
  api?: AnalysisExportApi
  triggerBrowserDownload?: (blob: Blob, fileName: string) => void
  onExportCreated?: (item: AnalysisExportItem) => void
}

export function ExportModal(props: ExportModalProps) {
  if (!props.isOpen) {
    return null
  }
  const mountKey = `${props.canvasId}:${props.nodeId}:${props.port ?? 'output'}:${props.initialExport?.id ?? ''}`
  return <ExportModalContent key={mountKey} {...props} />
}

function ExportModalContent({
  onClose,
  canvasId,
  canvasName,
  canvasVersion,
  nodeId,
  nodeLabel,
  port = 'output',
  parameters,
  missingRunParameters = false,
  requiredParameterNames = [],
  plan,
  hasTempExcelDependency,
  hasUnsavedChanges = false,
  initialExport = null,
  api = DEFAULT_ANALYSIS_EXPORT_API,
  triggerBrowserDownload = triggerBrowserBlobDownload,
  onExportCreated,
}: ExportModalProps) {
  const [exportFormat, setExportFormat] = useState<AnalysisExportFormat>('xlsx')
  const [exportsList, setExportsList] = useState<AnalysisExportItem[]>([])
  const [listHasMore, setListHasMore] = useState(false)
  const [listTruncated, setListTruncated] = useState(false)
  // 严禁在实时受权列表返回前直接信任外部传入的旧导出快照，避免撤权后残留文件名/行数/哈希。
  const [selectedExport, setSelectedExport] = useState<AnalysisExportItem | null>(null)
  const [verifyResult, setVerifyResult] = useState<AnalysisExportVerifyResponse | null>(null)
  const [loadingList, setLoadingList] = useState(true)
  const [creating, setCreating] = useState(false)
  const [downloading, setDownloading] = useState(false)
  const [verifying, setVerifying] = useState(false)
  const [actionError, setActionError] = useState<string | null>(null)
  const [downloadSuccessFile, setDownloadSuccessFile] = useState<string | null>(null)

  const sessionTokenRef = useRef(0)
  const selectedExportRef = useRef<AnalysisExportItem | null>(null)
  const initialPreferredIdRef = useRef<string | null>(initialExport?.id ?? null)

  const tempExcelBlocked = useMemo(
    () => hasTempExcelDependency ?? detectTempExcelDependency(plan, nodeId),
    [hasTempExcelDependency, nodeId, plan],
  )

  const busy = creating || downloading || verifying

  const clearSensitiveDetailState = useCallback((removeExportId?: string) => {
    selectedExportRef.current = null
    initialPreferredIdRef.current = null
    setSelectedExport(null)
    setVerifyResult(null)
    setDownloadSuccessFile(null)
    if (removeExportId) {
      setExportsList((prev) => prev.filter((item) => item.id !== removeExportId))
    } else {
      setExportsList([])
      setListHasMore(false)
      setListTruncated(false)
    }
  }, [])

  const applyExportsListResult = useCallback((response: AnalysisExportList) => {
    const items = response.items
    setExportsList(items)
    setListHasMore(Boolean(response.has_more))
    setListTruncated(Boolean(response.truncated))

    const prevSelected = selectedExportRef.current
    const preferredId = prevSelected?.id ?? initialPreferredIdRef.current
    initialPreferredIdRef.current = null

    const matched = preferredId ? items.find((item) => item.id === preferredId) : undefined
    const nextSelected = matched ?? items[0] ?? null
    const selectionChanged = (prevSelected?.id ?? null) !== (nextSelected?.id ?? null)

    selectedExportRef.current = nextSelected
    setSelectedExport(nextSelected)

    if (!matched || selectionChanged || nextSelected === null) {
      setVerifyResult(null)
      setDownloadSuccessFile(null)
    } else if (nextSelected.can_download === false) {
      setDownloadSuccessFile(null)
    }
  }, [])

  const refreshExportsList = useCallback(
    (options?: { preserveError?: boolean }) => {
      const token = sessionTokenRef.current
      setLoadingList(true)
      if (!options?.preserveError) {
        setActionError(null)
      }
      void api
        .listExports({ canvas_id: canvasId, limit: 20 })
        .then((response) => {
          if (sessionTokenRef.current !== token) {
            return
          }
          applyExportsListResult(response)
        })
        .catch((error: unknown) => {
          if (sessionTokenRef.current !== token) {
            return
          }
          if (isAccessDeniedError(error)) {
            clearSensitiveDetailState()
          }
          if (!options?.preserveError) {
            const message = resolveActionErrorMessage(error, 'list')
            if (message) {
              setActionError(message)
            }
          }
        })
        .finally(() => {
          if (sessionTokenRef.current === token) {
            setLoadingList(false)
          }
        })
    },
    [api, applyExportsListResult, canvasId, clearSensitiveDetailState],
  )

  const handleManualRefresh = useCallback(() => {
    refreshExportsList()
  }, [refreshExportsList])

  useEffect(() => {
    let active = true
    const token = sessionTokenRef.current + 1
    sessionTokenRef.current = token
    void api
      .listExports({ canvas_id: canvasId, limit: 20 })
      .then((response) => {
        if (!active || sessionTokenRef.current !== token) {
          return
        }
        applyExportsListResult(response)
      })
      .catch((error: unknown) => {
        if (!active || sessionTokenRef.current !== token) {
          return
        }
        if (isAccessDeniedError(error)) {
          clearSensitiveDetailState()
        }
        const message = resolveActionErrorMessage(error, 'list')
        if (message) {
          setActionError(message)
        }
      })
      .finally(() => {
        if (active && sessionTokenRef.current === token) {
          setLoadingList(false)
        }
      })
    return () => {
      active = false
      sessionTokenRef.current += 1
    }
  }, [api, applyExportsListResult, canvasId, clearSensitiveDetailState])

  const handleCreateExport = useCallback(async () => {
    if (tempExcelBlocked || hasUnsavedChanges || missingRunParameters || busy) {
      return
    }
    const token = sessionTokenRef.current
    setCreating(true)
    setActionError(null)
    setDownloadSuccessFile(null)
    setVerifyResult(null)
    try {
      const created = await api.createExport(canvasId, {
        version: canvasVersion,
        node_id: nodeId,
        port,
        export_format: exportFormat,
        ...(parameters && Object.keys(parameters).length > 0 ? { parameters } : {}),
      })
      if (sessionTokenRef.current !== token) {
        return
      }
      selectedExportRef.current = created
      initialPreferredIdRef.current = null
      setSelectedExport(created)
      setExportsList((prev) => [created, ...prev.filter((item) => item.id !== created.id)])
      onExportCreated?.(created)
    } catch (error) {
      if (sessionTokenRef.current !== token) {
        return
      }
      const message = resolveActionErrorMessage(error, 'create')
      if (message) {
        setActionError(message)
      }
    } finally {
      if (sessionTokenRef.current === token) {
        setCreating(false)
      }
    }
  }, [
    api,
    busy,
    canvasId,
    canvasVersion,
    exportFormat,
    hasUnsavedChanges,
    missingRunParameters,
    nodeId,
    onExportCreated,
    parameters,
    port,
    tempExcelBlocked,
  ])

  const handleDownload = useCallback(async () => {
    if (!selectedExport || selectedExport.can_download === false || busy) {
      return
    }
    const targetExportId = selectedExport.id
    const targetFileName = selectedExport.file_name
    const token = sessionTokenRef.current
    setDownloading(true)
    setActionError(null)
    setDownloadSuccessFile(null)
    try {
      const payload = await api.downloadExport(targetExportId)
      if (sessionTokenRef.current !== token) {
        return
      }
      const resolvedFileName = payload.fileName?.trim() || targetFileName
      triggerBrowserDownload(payload.blob, resolvedFileName)
      setDownloadSuccessFile(resolvedFileName)
    } catch (error) {
      if (sessionTokenRef.current !== token) {
        return
      }
      const message = resolveActionErrorMessage(error, 'download')
      if (message) {
        setActionError(message)
      }
      if (isAccessDeniedError(error)) {
        clearSensitiveDetailState(targetExportId)
        refreshExportsList({ preserveError: true })
      } else if (error instanceof ApiError && error.code === ErrorCode.EXPORT_STALE) {
        setDownloadSuccessFile(null)
        refreshExportsList({ preserveError: true })
      }
    } finally {
      if (sessionTokenRef.current === token) {
        setDownloading(false)
      }
    }
  }, [api, busy, clearSensitiveDetailState, refreshExportsList, selectedExport, triggerBrowserDownload])

  const handleVerify = useCallback(async () => {
    if (!selectedExport || busy) {
      return
    }
    const targetExportId = selectedExport.id
    const token = sessionTokenRef.current
    setVerifying(true)
    setActionError(null)
    try {
      const result = await api.verifyExport(targetExportId)
      if (sessionTokenRef.current !== token) {
        return
      }
      setVerifyResult(result)
    } catch (error) {
      if (sessionTokenRef.current !== token) {
        return
      }
      const message = resolveActionErrorMessage(error, 'verify')
      if (message) {
        setActionError(message)
      }
      if (isAccessDeniedError(error)) {
        clearSensitiveDetailState(targetExportId)
        refreshExportsList({ preserveError: true })
      }
    } finally {
      if (sessionTokenRef.current === token) {
        setVerifying(false)
      }
    }
  }, [api, busy, clearSensitiveDetailState, refreshExportsList, selectedExport])

  const handleSelectHistoryItem = useCallback((item: AnalysisExportItem) => {
    selectedExportRef.current = item
    setSelectedExport(item)
    setVerifyResult(null)
    setActionError(null)
    setDownloadSuccessFile(null)
  }, [])

  const verifyMeta = verifyResult ? VERIFY_STATUS_META[verifyResult.status] : null

  return (
    <Modal.Backdrop
      isOpen
      onOpenChange={(open) => {
        if (!open && !busy) {
          onClose()
        }
      }}
    >
      <Modal.Container placement="center" className="p-4 sm:p-6">
        <Modal.Dialog
          // React Flow 约定类名（isInputDOMNode），防止底层画布拦截弹窗内键盘事件
          // eslint-disable-next-line better-tailwindcss/no-unknown-classes
          className="nokey flex max-h-[min(88dvh,860px)] w-full max-w-[720px] flex-col overflow-hidden rounded-lg"
        >
          <Modal.CloseTrigger isDisabled={busy} />
          <Modal.Header className="shrink-0">
            <div className="flex items-center gap-2.5">
              <FileSpreadsheet className="size-5 shrink-0 text-accent" aria-hidden="true" />
              <div className="min-w-0">
                <Modal.Heading>导出分析结果</Modal.Heading>
                <p className="mt-0.5 text-xs text-muted">
                  支持数据表格、静态图片（SVG/PNG）、PDF
                  报告与可编辑文档（Word/PPT），均由服务端按实时权限生成并强制二次复核。
                </p>
              </div>
            </div>
          </Modal.Header>

          <Modal.Body className="min-h-0 flex-1 overflow-y-auto overscroll-contain text-sm">
            <div className="grid min-w-0 grid-cols-1 gap-4">
              {/* 当前目标节点上下文 */}
              <section
                aria-label="导出目标信息"
                className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-separator bg-surface-secondary px-3.5 py-2.5"
              >
                <div className="flex min-w-0 flex-wrap items-center gap-2 text-xs text-muted">
                  <span className="font-medium text-foreground">{canvasName || '当前画布'}</span>
                  <Chip size="sm" variant="soft">
                    画布 v{formatNumber(canvasVersion)}
                  </Chip>
                  <Chip size="sm" variant="soft" color="accent">
                    节点：{nodeLabel ? `${nodeLabel} (${nodeId})` : nodeId}
                  </Chip>
                  {port !== 'output' && (
                    <Chip size="sm" variant="soft">
                      端口：{port}
                    </Chip>
                  )}
                  {parameters && Object.keys(parameters).length > 0 && (
                    <Chip size="sm" variant="soft" color="accent" data-testid="export-bound-params-chip">
                      运行参数：{formatRunParametersSummary(parameters)}
                    </Chip>
                  )}
                </div>
              </section>

              {/* 临时零落盘表格拦截提示（后端同样强制校验返回 422） */}
              {tempExcelBlocked && (
                <Alert status="warning" data-testid="temp-excel-export-warning">
                  <Alert.Indicator />
                  <Alert.Content>
                    <Alert.Title>包含未持久化临时表格输入，无法生成可复核持久导出</Alert.Title>
                    <Alert.Description>
                      该节点上游依赖本地零落盘临时 Excel/CSV
                      输入，无法长期追溯来源与供他人复核。请先在画布中将该表格显式保存为持久文件数据集，再发起正式导出。
                    </Alert.Description>
                  </Alert.Content>
                </Alert>
              )}

              {/* 未保存改动提醒 */}
              {!tempExcelBlocked && hasUnsavedChanges && (
                <Alert status="warning" data-testid="unsaved-canvas-export-warning">
                  <Alert.Indicator />
                  <Alert.Content>
                    <Alert.Title>画布存在未保存修改</Alert.Title>
                    <Alert.Description>
                      正式导出必须绑定已保存的画布版本。请先保存当前画布，再生成可复核导出文件。
                    </Alert.Description>
                  </Alert.Content>
                </Alert>
              )}

              {/* 参数化端口缺少成功运行快照拦截 */}
              {!tempExcelBlocked && !hasUnsavedChanges && missingRunParameters && (
                <Alert status="warning" data-testid="missing-run-params-export-warning">
                  <Alert.Indicator />
                  <Alert.Content>
                    <Alert.Title>当前节点缺少有效的成功运行参数快照</Alert.Title>
                    <Alert.Description>
                      该节点依赖画布参数
                      {requiredParameterNames.length > 0 ? `（${requiredParameterNames.join('、')}）` : ''}
                      ，且尚未在当前版本下以明确参数成功运行（或最近一次运行已失败、取消、失效）。为防止沿用其他端口参数造成数据错配，请先成功运行该节点后再发起正式导出。
                    </Alert.Description>
                  </Alert.Content>
                </Alert>
              )}

              {/* 导出格式选择与生成触发 */}
              <section
                aria-label="生成新导出"
                className="grid grid-cols-1 gap-3 rounded-lg border border-separator bg-surface p-3.5 sm:grid-cols-[minmax(0,1fr)_auto] sm:items-end"
              >
                <ProSelect
                  label="导出文件格式"
                  value={exportFormat}
                  onChange={(nextValue) => {
                    if (isAnalysisExportFormat(nextValue)) {
                      setExportFormat(nextValue)
                    }
                  }}
                  options={FORMAT_OPTIONS}
                  disabled={busy || tempExcelBlocked || hasUnsavedChanges || missingRunParameters}
                  data-testid="export-format-select"
                />
                <Button
                  variant="primary"
                  isDisabled={busy || tempExcelBlocked || hasUnsavedChanges || missingRunParameters}
                  isPending={creating}
                  onPress={() => {
                    void handleCreateExport()
                  }}
                  data-testid="create-analysis-export-btn"
                >
                  <FileSpreadsheet className="size-4" aria-hidden="true" />
                  {creating ? '服务端计算中…' : '生成后端导出'}
                </Button>
              </section>

              {/* 统一错误提示 */}
              {actionError && (
                <Alert status="danger" role="alert" data-testid="export-error-alert">
                  <Alert.Indicator />
                  <Alert.Content>
                    <Alert.Title>操作未完成</Alert.Title>
                    <Alert.Description>{actionError}</Alert.Description>
                  </Alert.Content>
                </Alert>
              )}

              {/* 下载成功反馈 */}
              {downloadSuccessFile && (
                <Alert status="success" data-testid="export-download-success">
                  <Alert.Indicator>
                    <CheckCircle2 className="size-4" aria-hidden="true" />
                  </Alert.Indicator>
                  <Alert.Content>
                    <Alert.Title>二次复核通过，已开始下载</Alert.Title>
                    <Alert.Description>文件名：{downloadSuccessFile}</Alert.Description>
                  </Alert.Content>
                </Alert>
              )}

              {/* 当前选中导出记录的复核依据、下载与重算复核 */}
              {selectedExport && (
                <section
                  aria-label="导出证据与复核操作"
                  data-testid="export-evidence-panel"
                  className="grid grid-cols-1 gap-3 rounded-lg border border-separator bg-surface p-4"
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex min-w-0 flex-wrap items-center gap-2">
                      <h3 className="text-sm font-semibold text-foreground">导出复核依据</h3>
                      <Chip size="sm" color="accent" variant="soft">
                        {EXPORT_FORMAT_LABELS[selectedExport.export_format]}
                      </Chip>
                      <Chip size="sm" variant="soft">
                        {formatNumber(selectedExport.row_count)} 行
                      </Chip>
                      <Chip size="sm" variant="soft">
                        {formatBytes(selectedExport.file_size_bytes)}
                      </Chip>
                    </div>
                    <span className="text-xs text-muted tabular-nums">
                      生成于 {formatDateTime(selectedExport.created_at)}
                    </span>
                  </div>

                  {/* 关键溯源元数据 */}
                  <dl className="grid grid-cols-1 gap-2 rounded-md bg-surface-secondary p-3 text-xs sm:grid-cols-2">
                    <div className="flex flex-col gap-0.5">
                      <dt className="text-muted">画布版本与目标节点</dt>
                      <dd className="font-medium text-foreground tabular-nums">
                        v{formatNumber(selectedExport.evidence.canvas_version)} · {selectedExport.evidence.node_id}（
                        {selectedExport.evidence.port}）
                      </dd>
                    </div>
                    <div className="flex flex-col gap-0.5">
                      <dt className="text-muted">运行标识（run_id）</dt>
                      <dd className="font-mono break-all text-foreground" data-testid="evidence-run-id">
                        {selectedExport.run_id}
                      </dd>
                    </div>
                    <div className="flex flex-col gap-0.5 sm:col-span-2">
                      <dt className="text-muted">结果规范化 SHA-256</dt>
                      <dd className="font-mono break-all text-foreground" data-testid="evidence-result-sha256">
                        {selectedExport.result_sha256}
                      </dd>
                    </div>
                    <div className="flex flex-col gap-0.5 sm:col-span-2">
                      <dt className="text-muted">执行计划快照哈希</dt>
                      <dd className="font-mono break-all text-muted">{selectedExport.evidence.plan_sha256}</dd>
                    </div>
                  </dl>

                  {/* 依赖来源清单 */}
                  <div className="grid gap-1.5">
                    <div className="text-xs font-medium text-muted">
                      依赖来源数据集（{formatNumber((selectedExport.evidence.sources ?? []).length)} 项）
                    </div>
                    {(selectedExport.evidence.sources ?? []).length === 0 ? (
                      <p className="text-xs text-muted">{EMPTY_DISPLAY}</p>
                    ) : (
                      <ul className="grid gap-1.5" data-testid="evidence-sources-list">
                        {(selectedExport.evidence.sources ?? []).map((src) => (
                          <li
                            key={src.dataset_id}
                            className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-separator bg-surface-secondary px-3 py-2 text-xs"
                          >
                            <div className="flex min-w-0 flex-wrap items-center gap-1.5">
                              <span className="font-medium text-foreground">{src.name}</span>
                              <Chip size="sm" variant="soft">
                                {DATASET_KIND_LABELS[src.kind]}
                              </Chip>
                              <Chip size="sm" variant="soft">
                                {ROW_SCOPE_LABELS[src.row_scope_mode]}
                              </Chip>
                            </div>
                            <div className="flex items-center gap-2 text-muted tabular-nums">
                              <span>版本 v{formatNumber(src.version)}</span>
                              {src.input_version != null && (
                                <span data-testid={`source-input-version-${src.dataset_id}`}>
                                  输入版本 v{formatNumber(src.input_version)}
                                </span>
                              )}
                            </div>
                          </li>
                        ))}
                      </ul>
                    )}
                  </div>

                  {/* 来源数据变化导致旧导出不可下载时的清晰提示（保留源数据重算复核入口） */}
                  {selectedExport.can_download === false && (
                    <Alert status="warning" data-testid="export-stale-download-notice">
                      <Alert.Indicator />
                      <Alert.Content>
                        <Alert.Title>来源数据已更新，旧导出文件已不可继续下载</Alert.Title>
                        <Alert.Description className="text-xs">
                          当前账号仍具备核验权限，可点击「源数据重算复核」核对差异，或上方重新生成最新导出文件。
                        </Alert.Description>
                      </Alert.Content>
                    </Alert>
                  )}

                  {/* 下载与源数据重算复核操作 */}
                  <div className="flex flex-wrap items-center gap-2 pt-1">
                    <Button
                      variant="primary"
                      size="sm"
                      isDisabled={busy || selectedExport.can_download === false}
                      isPending={downloading}
                      onPress={() => {
                        void handleDownload()
                      }}
                      data-testid="download-analysis-export-btn"
                    >
                      <Download className="size-4" aria-hidden="true" />
                      {downloading ? '复核并下载中…' : '后端复核下载'}
                    </Button>
                    <Button
                      variant="secondary"
                      size="sm"
                      isDisabled={busy}
                      isPending={verifying}
                      onPress={() => {
                        void handleVerify()
                      }}
                      data-testid="verify-analysis-export-btn"
                    >
                      <ShieldCheck className="size-4" aria-hidden="true" />
                      {verifying ? '正在从源数据重算…' : '源数据重算复核'}
                    </Button>
                  </div>

                  {/* 源数据重算复核结果 */}
                  {verifyResult && verifyMeta && (
                    <Alert status={verifyMeta.alertStatus} data-testid="export-verify-result">
                      <Alert.Indicator>
                        {verifyResult.verified ? (
                          <ShieldCheck className="size-4" aria-hidden="true" />
                        ) : (
                          <ShieldAlert className="size-4" aria-hidden="true" />
                        )}
                      </Alert.Indicator>
                      <Alert.Content>
                        <div className="flex flex-wrap items-center gap-2">
                          <Alert.Title>源数据重算复核结果</Alert.Title>
                          <Chip size="sm" color={verifyMeta.chipColor} variant="soft" data-testid="verify-status-chip">
                            {verifyMeta.label}
                          </Chip>
                        </div>
                        <Alert.Description>
                          <p className="mt-1">{verifyResult.reason}</p>
                          <div className="mt-2 flex flex-wrap items-center gap-x-4 gap-y-1 text-xs tabular-nums">
                            <span>哈希比对：{verifyResult.hash_matched ? '一致' : '不一致'}</span>
                            <span>行数比对：{verifyResult.row_count_matched ? '一致' : '不一致'}</span>
                            <span>核心指标：{verifyResult.metrics_matched ? '一致' : '不一致'}</span>
                            {verifyResult.expected_row_count != null && verifyResult.recomputed_row_count != null && (
                              <span>
                                行数：{formatNumber(verifyResult.expected_row_count)} →{' '}
                                {formatNumber(verifyResult.recomputed_row_count)}
                              </span>
                            )}
                            <span>复核时间：{formatDateTime(verifyResult.verified_at)}</span>
                          </div>
                        </Alert.Description>
                      </Alert.Content>
                    </Alert>
                  )}
                </section>
              )}

              {/* 本画布历史可见导出清单 */}
              <section aria-label="近期导出记录" className="grid gap-2">
                <div className="flex items-center justify-between gap-2">
                  <h3 className="text-xs font-medium text-muted">近期导出记录（{formatNumber(exportsList.length)}）</h3>
                  <Button variant="ghost" size="sm" isDisabled={loadingList || busy} onPress={handleManualRefresh}>
                    <RefreshCw className="size-3.5" aria-hidden="true" />
                    刷新
                  </Button>
                </div>

                {loadingList ? (
                  <div className="flex items-center gap-2 rounded-lg border border-separator bg-surface-secondary px-3.5 py-3 text-xs text-muted">
                    <Spinner size="sm" />
                    <span>正在加载导出记录…</span>
                  </div>
                ) : exportsList.length === 0 ? (
                  <p className="rounded-lg border border-separator bg-surface-secondary px-3.5 py-3 text-xs text-muted">
                    暂无历史导出记录。选择格式后点击「生成后端导出」即可生成带复核依据的表格文件。
                  </p>
                ) : (
                  <ul className="grid gap-1.5" data-testid="export-history-list">
                    {exportsList.map((item) => {
                      const isActive = selectedExport?.id === item.id
                      return (
                        <li key={item.id}>
                          <button
                            type="button"
                            onClick={() => {
                              handleSelectHistoryItem(item)
                            }}
                            aria-pressed={isActive}
                            className={`flex w-full items-center justify-between gap-2 rounded-lg border px-3 py-2 text-start text-xs transition-colors ${
                              isActive
                                ? 'border-accent bg-surface-secondary text-foreground'
                                : 'border-separator bg-surface text-muted hover:bg-surface-secondary hover:text-foreground'
                            }`}
                          >
                            <div className="flex min-w-0 items-center gap-2">
                              <Chip size="sm" variant="soft" color={isActive ? 'accent' : 'default'}>
                                {item.export_format.toUpperCase()}
                              </Chip>
                              {item.can_download === false && (
                                <Chip size="sm" variant="soft" color="warning">
                                  来源已变
                                </Chip>
                              )}
                              <span className="truncate font-medium text-foreground">{item.file_name}</span>
                              <span className="shrink-0 tabular-nums">
                                v{formatNumber(item.canvas_version)} · {formatNumber(item.row_count)} 行
                              </span>
                            </div>
                            <span className="shrink-0 tabular-nums">{formatDateTime(item.created_at)}</span>
                          </button>
                        </li>
                      )
                    })}
                  </ul>
                )}
                {!loadingList && (listHasMore || listTruncated) && (
                  <Alert status="warning" data-testid="export-list-truncated-notice">
                    <Alert.Indicator />
                    <Alert.Content>
                      <Alert.Description className="text-xs">
                        {listTruncated
                          ? '导出历史列表已达到单次权限复核扫描上限，仅展示最近受权记录；更早记录可能被截断未完全列出。'
                          : '当前仅展示最近 20 条受权导出记录，仍有更多历史导出未显示。'}
                      </Alert.Description>
                    </Alert.Content>
                  </Alert>
                )}
              </section>
            </div>
          </Modal.Body>

          <Modal.Footer className="shrink-0">
            <Button variant="ghost" isDisabled={busy} onPress={onClose}>
              关闭
            </Button>
          </Modal.Footer>
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
