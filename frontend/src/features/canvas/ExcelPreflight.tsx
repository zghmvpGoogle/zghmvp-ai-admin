import { Button, Chip, Input } from '@heroui/react'
import { AlertTriangle, Check, ChevronDown, ChevronRight, Clock, RefreshCw } from 'lucide-react'
import { useCallback, useEffect, useRef, useState } from 'react'
import { FileTrigger } from 'react-aria-components'
import type {
  ExcelGridRow,
  ExcelMergedSpan,
  ExcelPreview,
  ExcelSuggestedColumn,
  InspectAnalysisExcelBody,
  Plan,
} from '@/api/generated/model'
import { inspectAnalysisExcel } from '@/api/generated/react-query/analysis/analysis'
import { ProCheckbox } from '@/components/common/ProCheckbox'
import { ProNumberInput } from '@/components/common/ProNumberInput'
import { ProSelect } from '@/components/common/ProSelect'
import { ApiError } from '@/lib/api-client'
import { formatNumber } from '@/lib/format'
import { sessionStore } from '@/stores/session-store'
import { Dialog } from './Dialogs'
import { excelColumnsOf, nodeDisplayName, safeAncestors } from './model'
import { formatDataType, type Catalogue } from './schema'

export interface SelectedExcelColumn {
  readonly index: number
  readonly name: string
  readonly kind: 'dimension' | 'measure'
}

export interface CachedExcelBinding {
  readonly nodeId: string
  readonly file: File
  readonly sheet: string
  readonly header: number
  readonly headerEnd: number
  readonly headerSeparator: string
  readonly dataStart?: number
  readonly skipTailRows: number
  readonly fillMergedCells: boolean
  readonly ignoreHidden: boolean
  readonly formulaErrorsAsNull: boolean
  readonly selectedColumns: readonly SelectedExcelColumn[]
}

interface Prepared {
  run_id?: string
  excel_inputs?: Record<string, string>
}
interface TicketResult {
  ticket: string
  issuedAt: number
  binding: CachedExcelBinding
}
interface RevisionStore {
  getState: () => { revision: string; saved?: unknown }
  subscribe: (
    listener: (state: { revision: string; saved?: unknown }, prev: { revision: string; saved?: unknown }) => void,
  ) => () => void
}
interface Prompt {
  mode: 'run' | 'configure'
  run: string
  node: string
  nodeLabel: string
  expectedColumns?: Record<string, 'dimension' | 'measure'>
  index: number
  total: number
  deadline?: number
  initialBinding?: CachedExcelBinding
  initialError?: string
  reusableBinding?: CachedExcelBinding
  finish: (result: TicketResult | null) => void
}

interface EditableColumn {
  index: number
  letter: string
  header: string
  included: boolean
  name: string
  kind: 'dimension' | 'measure'
  dataType: '数值' | '文本'
}

class PreflightError extends Error {}

const TICKET_TTL_MS = 240_000
const ACCEPTED_FILE_TYPES = ['.xlsx', '.csv', '.tsv']
const ACCEPTED_NAME_PATTERN = /\.(xlsx|csv|tsv)$/i
const FIELD_NAME_RE = /^[a-zA-Z\u4e00-\u9fff][a-zA-Z0-9_\u4e00-\u9fff]{0,62}$/

const nowMs = () => Date.now()

function savedIdOf(saved: unknown): string | undefined {
  if (saved && typeof saved === 'object' && 'id' in saved && typeof saved.id === 'string') {
    return saved.id
  }
  return undefined
}

function columnsFromBinding(binding: CachedExcelBinding): Record<string, 'dimension' | 'measure'> {
  return Object.fromEntries(binding.selectedColumns.map((col) => [col.name, col.kind]))
}

function columnsMatch(
  binding: CachedExcelBinding,
  expected: Record<string, 'dimension' | 'measure'> | undefined,
): boolean {
  if (!expected || Object.keys(expected).length === 0) return true
  const actual = columnsFromBinding(binding)
  const expectedKeys = Object.keys(expected)
  if (Object.keys(actual).length !== expectedKeys.length) return false
  return expectedKeys.every((key) => actual[key] === expected[key])
}

function buildStructurePayload(binding: {
  sheet: string
  header: number
  headerEnd: number
  headerSeparator: string
  dataStart?: number
  skipTailRows: number
  fillMergedCells: boolean
  ignoreHidden: boolean
  formulaErrorsAsNull: boolean
}): Partial<InspectAnalysisExcelBody> {
  return {
    sheet: binding.sheet,
    header: binding.header,
    header_end: binding.headerEnd > binding.header ? binding.headerEnd : binding.header,
    header_separator: binding.headerSeparator,
    data_start: binding.dataStart ?? null,
    skip_tail_rows: binding.skipTailRows,
    fill_merged_cells: binding.fillMergedCells,
    ignore_hidden: binding.ignoreHidden,
    formula_errors_as_null: binding.formulaErrorsAsNull,
  }
}

function suggestionsToEditable(
  suggestions: ExcelSuggestedColumn[],
  expected?: Record<string, 'dimension' | 'measure'>,
): EditableColumn[] {
  const hasExpected = Boolean(expected && Object.keys(expected).length > 0)
  return suggestions.map((s) => {
    const matchedKind = hasExpected ? expected?.[s.name] : undefined
    return {
      index: s.index,
      letter: s.letter,
      header: s.header,
      included: hasExpected ? matchedKind !== undefined : true,
      name: s.name,
      kind: matchedKind ?? s.kind,
      dataType: s.data_type,
    }
  })
}

// 文件、预览和凭据都不进入工作副本、查询缓存或对话。多入口按本次祖先闭包逐个确认。
// 设计期本页内存仅暂存同画布的 File 与列结构配置，切换画布/会话/刷新立即清空。
export function useExcelPreflight(store?: RevisionStore) {
  const [prompt, show] = useState<Prompt>()
  const [cachedFiles, setCachedFiles] = useState<Record<string, CachedExcelBinding>>({})
  const pending = useRef<Prompt | null>(null)
  const cacheRef = useRef<Record<string, CachedExcelBinding>>({})

  const updateCache = useCallback(
    (updater: (prev: Record<string, CachedExcelBinding>) => Record<string, CachedExcelBinding>) => {
      const next = updater(cacheRef.current)
      cacheRef.current = next
      setCachedFiles(next)
    },
    [],
  )

  const setNodeCache = useCallback(
    (nodeId: string, binding: CachedExcelBinding) => {
      updateCache((prev) => ({ ...prev, [nodeId]: binding }))
    },
    [updateCache],
  )

  const clearNode = useCallback(
    (nodeId: string) => {
      updateCache((prev) => {
        if (!(nodeId in prev)) return prev
        return Object.fromEntries(Object.entries(prev).filter(([key]) => key !== nodeId))
      })
    },
    [updateCache],
  )

  const clearAll = useCallback(() => {
    if (Object.keys(cacheRef.current).length === 0) return
    cacheRef.current = {}
    setCachedFiles({})
  }, [])

  useEffect(() => {
    const unsubscribe = sessionStore.subscribe((state, before) => {
      if (state.sessionVersion !== before.sessionVersion) {
        pending.current?.finish(null)
        clearAll()
      }
    })
    const unsubscribeStore = store?.subscribe((state, before) => {
      if (savedIdOf(state.saved) !== savedIdOf(before.saved)) {
        clearAll()
      }
      if (state.revision !== before.revision || state.saved !== before.saved) pending.current?.finish(null)
    })
    return () => {
      unsubscribe()
      unsubscribeStore?.()
      pending.current?.finish(null)
      cacheRef.current = {}
    }
  }, [store, clearAll])

  async function inspectCachedSilently(run: string, cached: CachedExcelBinding): Promise<TicketResult> {
    const controller = new AbortController()
    const xlsx = await encode(cached.file, controller.signal)
    const response = await inspectAnalysisExcel(
      {
        run_id: run,
        node_id: cached.nodeId,
        xlsx,
        ...buildStructurePayload(cached),
        selected_columns: cached.selectedColumns.map((col) => ({
          index: col.index,
          name: col.name,
          kind: col.kind,
        })),
      },
      { signal: controller.signal, cache: 'no-store' },
    )
    if (response.status !== 200 || !response.data.ticket) {
      throw new PreflightError('缓存的表格文件核对未通过，请重新确认。')
    }
    return {
      ticket: response.data.ticket,
      issuedAt: Date.now(),
      binding: cached,
    }
  }

  async function configureNode(
    plan: Plan,
    nodeId: string,
    specs?: Catalogue,
  ): Promise<Record<string, 'dimension' | 'measure'> | null> {
    if (pending.current) throw new Error('请先完成或取消当前文件选择')
    const existing = cacheRef.current[nodeId]
    const run = crypto.randomUUID()
    const result = await new Promise<TicketResult | null>((resolve) => {
      const next: Prompt = {
        mode: 'configure',
        run,
        node: nodeId,
        nodeLabel: nodeDisplayName(plan, nodeId, specs),
        index: 0,
        total: 1,
        reusableBinding: existing,
        finish(value) {
          if (pending.current !== next) return
          pending.current = null
          show(undefined)
          resolve(value)
        },
      }
      pending.current = next
      show(next)
    })
    if (!result) return null
    setNodeCache(nodeId, result.binding)
    return columnsFromBinding(result.binding)
  }

  async function prepare(
    plan: Plan,
    target: string | undefined,
    _datasets?: unknown,
    specs?: Catalogue,
    options?: { reuseCached?: boolean },
  ): Promise<Prepared | null> {
    const nodes = (target ? safeAncestors(plan, target) : plan.nodes).filter((n) => n.type === 'excel')
    if (!nodes.length) return {}
    if (pending.current) throw new Error('请先完成或取消当前文件选择')
    const session = sessionStore.getState().sessionVersion
    const startSnapshot = store?.getState()
    const run = crypto.randomUUID()
    const inputs: Record<string, string> = {}
    let deadline: number | undefined
    const reuseCached = Boolean(options?.reuseCached)
    for (const [index, node] of nodes.entries()) {
      const expectedColumns = excelColumnsOf(node)
      if (!expectedColumns || Object.keys(expectedColumns).length === 0) {
        throw new Error('请先为表格输入节点选择本地 .xlsx / .csv 文件')
      }
      if (deadline !== undefined && Date.now() >= deadline) {
        throw new PreflightError('首个表格凭据已过期，请重新发起运行。')
      }
      const existing = cacheRef.current[node.id]
      const validCached = existing && columnsMatch(existing, expectedColumns) ? existing : undefined
      if (existing && !validCached) clearNode(node.id)

      let result: TicketResult | null = null
      let fallbackError: string | undefined
      if (reuseCached && validCached) {
        try {
          result = await inspectCachedSilently(run, validCached)
        } catch (cause) {
          fallbackError =
            cause instanceof ApiError || cause instanceof PreflightError
              ? cause.message
              : '无法核对缓存的表格文件，请重新确认或更换文件。'
        }
      }

      if (!result) {
        result = await new Promise<TicketResult | null>((resolve) => {
          const next: Prompt = {
            mode: 'run',
            run,
            node: node.id,
            nodeLabel: nodeDisplayName(plan, node.id, specs),
            expectedColumns,
            index,
            total: nodes.length,
            deadline,
            initialBinding: fallbackError ? validCached : undefined,
            initialError: fallbackError,
            reusableBinding: !fallbackError ? validCached : undefined,
            finish(value) {
              if (pending.current !== next) return
              pending.current = null
              show(undefined)
              resolve(value)
            },
          }
          pending.current = next
          show(next)
        })
      }
      if (!result || sessionStore.getState().sessionVersion !== session) return null
      if (
        store &&
        startSnapshot &&
        (store.getState().revision !== startSnapshot.revision || store.getState().saved !== startSnapshot.saved)
      )
        return null
      if (deadline === undefined) deadline = result.issuedAt + TICKET_TTL_MS
      else if (Date.now() >= deadline) throw new PreflightError('首个表格凭据已过期，请重新发起运行。')
      setNodeCache(node.id, result.binding)
      inputs[node.id] = result.ticket
    }
    return { run_id: run, excel_inputs: inputs }
  }

  return {
    prepare,
    configureNode,
    bindManualTable: setNodeCache,
    clearNode,
    clearAll,
    cachedFiles,
    dialog: prompt && <WorkbookDialog key={`${prompt.run}:${prompt.node}`} {...prompt} />,
  }
}

function encode(file: File, signal: AbortSignal) {
  return new Promise<string>((resolve, reject) => {
    const reader = new FileReader()
    reader.onload = () => {
      const data = typeof reader.result === 'string' && reader.result.split(',')[1]
      if (data) resolve(data)
      else reject(new PreflightError('文件为空'))
    }
    reader.onabort = reader.onerror = () => {
      reject(new PreflightError('无法读取文件'))
    }
    signal.addEventListener(
      'abort',
      () => {
        reader.abort()
      },
      { once: true },
    )
    reader.readAsDataURL(file)
  })
}

function WorkbookDialog({
  mode: dialogMode,
  run,
  node,
  nodeLabel,
  expectedColumns,
  index,
  total,
  deadline,
  initialBinding,
  initialError,
  reusableBinding,
  finish,
}: Prompt) {
  const [file, setFile] = useState<File | undefined>(initialBinding?.file)
  const [sheets, setSheets] = useState<string[]>(initialBinding ? [initialBinding.sheet] : [])
  const [sheet, setSheet] = useState(initialBinding?.sheet ?? '')
  const [header, setHeader] = useState<number | null>(initialBinding?.header ?? 1)
  const [headerEnd, setHeaderEnd] = useState<number | null>(initialBinding?.headerEnd ?? initialBinding?.header ?? 1)
  const [headerSeparator, setHeaderSeparator] = useState(initialBinding?.headerSeparator ?? '_')
  const [dataStart, setDataStart] = useState<number | null>(initialBinding?.dataStart ?? null)
  const [skipTailRows, setSkipTailRows] = useState<number | null>(initialBinding?.skipTailRows ?? 0)
  const [fillMergedCells, setFillMergedCells] = useState(initialBinding?.fillMergedCells ?? true)
  const [ignoreHidden, setIgnoreHidden] = useState(initialBinding?.ignoreHidden ?? false)
  const [formulaErrorsAsNull, setFormulaErrorsAsNull] = useState(initialBinding?.formulaErrorsAsNull ?? true)
  const [advancedOpen, setAdvancedOpen] = useState(
    Boolean(
      initialBinding &&
      (initialBinding.headerEnd > initialBinding.header ||
        initialBinding.dataStart ||
        initialBinding.skipTailRows > 0 ||
        !initialBinding.fillMergedCells ||
        initialBinding.ignoreHidden ||
        !initialBinding.formulaErrorsAsNull),
    ),
  )

  const [columns, setColumns] = useState<string[]>([])
  const [headers, setHeaders] = useState<string[]>([])
  const [editableColumns, setEditableColumns] = useState<EditableColumn[]>(() =>
    initialBinding
      ? initialBinding.selectedColumns.map((col) => ({
          index: col.index,
          letter: String(col.index),
          header: col.name,
          included: true,
          name: col.name,
          kind: col.kind,
          dataType: col.kind === 'measure' ? '数值' : '文本',
        }))
      : [],
  )
  const [grid, setGrid] = useState<ExcelGridRow[]>([])
  const [mergedSpans, setMergedSpans] = useState<ExcelMergedSpan[]>([])
  const [detectedFormat, setDetectedFormat] = useState<'xlsx' | 'csv'>('xlsx')
  const [totalRows, setTotalRows] = useState(0)
  const [headerWarning, setHeaderWarning] = useState<string | null>(null)
  const [structureDirty, setStructureDirty] = useState(false)

  const [preview, setPreview] = useState<{ data: ExcelPreview; issuedAt: number }>()
  const [deadlineExpired, setDeadlineExpired] = useState(false)
  const [nowTs, setNowTs] = useState(() => Date.now())
  const [error, fail] = useState(initialError ?? '')
  const [busy, setBusy] = useState(false)
  const controller = useRef<AbortController | null>(null)
  useEffect(() => () => controller.current?.abort(), [])

  const effectiveHeader = header ?? 1
  const effectiveHeaderEnd = Math.max(effectiveHeader, headerEnd ?? effectiveHeader)
  const effectiveDataStart = dataStart !== null && dataStart > effectiveHeaderEnd ? dataStart : effectiveHeaderEnd + 1
  const effectiveSkipTail = Math.max(0, skipTailRows ?? 0)

  const activeDeadline = deadline ?? (preview ? preview.issuedAt + TICKET_TTL_MS : undefined)
  useEffect(() => {
    if (activeDeadline === undefined) return
    const timer = window.setInterval(() => {
      setNowTs(Date.now())
    }, 1000)
    return () => {
      window.clearInterval(timer)
    }
  }, [activeDeadline])

  const remainingSeconds = activeDeadline === undefined ? null : Math.max(0, Math.ceil((activeDeadline - nowTs) / 1000))
  const countdownText =
    remainingSeconds === null
      ? null
      : `${String(Math.floor(remainingSeconds / 60)).padStart(2, '0')}:${String(remainingSeconds % 60).padStart(2, '0')}`

  const currentStep = preview ? 3 : editableColumns.length > 0 ? 2 : 1
  const steps = ['选择文件与表头', '确认列结构', '核对预览'] as const

  useEffect(() => {
    if (deadline === undefined) return
    const remaining = Math.max(0, deadline - Date.now())
    const timer = window.setTimeout(() => {
      setDeadlineExpired(true)
      setPreview(undefined)
      fail('首个表格凭据已过期，请取消后重新发起运行。')
    }, remaining)
    return () => {
      window.clearTimeout(timer)
    }
  }, [deadline])

  useEffect(() => {
    if (!preview) return
    const ttl = deadline !== undefined ? Math.min(TICKET_TTL_MS, Math.max(0, deadline - Date.now())) : TICKET_TTL_MS
    const timer = window.setTimeout(() => {
      setPreview(undefined)
      fail('本次预览已过期，请重新核对。')
    }, ttl)
    return () => {
      window.clearTimeout(timer)
    }
  }, [preview, deadline])

  const chosenColumns = editableColumns.filter((c) => c.included)
  const invalidNameCol = chosenColumns.find((c) => !FIELD_NAME_RE.test(c.name.trim()))
  const duplicateNames = new Set(chosenColumns.map((c) => c.name.trim())).size !== chosenColumns.length
  const missingExpected =
    dialogMode === 'run' && expectedColumns
      ? Object.entries(expectedColumns).filter(
          ([name, kind]) => !chosenColumns.some((c) => c.name.trim() === name && c.kind === kind),
        )
      : []
  const extraExpected =
    dialogMode === 'run' && expectedColumns ? chosenColumns.filter((c) => !(c.name.trim() in expectedColumns)) : []

  const columnsReady =
    chosenColumns.length > 0 &&
    !invalidNameCol &&
    !duplicateNames &&
    !headerWarning &&
    !structureDirty &&
    missingExpected.length === 0 &&
    extraExpected.length === 0

  const clearStructure = () => {
    fail('')
    setPreview(undefined)
    setColumns([])
    setHeaders([])
    setEditableColumns([])
    setGrid([])
    setMergedSpans([])
    setHeaderWarning(null)
    setTotalRows(0)
    setStructureDirty(false)
  }

  const markStructureChanged = () => {
    fail('')
    setPreview(undefined)
    if (editableColumns.length > 0 || grid.length > 0) setStructureDirty(true)
  }

  const currentStructure = (overrides?: Partial<Parameters<typeof buildStructurePayload>[0]>) =>
    buildStructurePayload({
      sheet,
      header: effectiveHeader,
      headerEnd: effectiveHeaderEnd,
      headerSeparator,
      dataStart: dataStart !== null && dataStart > effectiveHeaderEnd ? dataStart : undefined,
      skipTailRows: effectiveSkipTail,
      fillMergedCells,
      ignoreHidden,
      formulaErrorsAsNull,
      ...overrides,
    })

  async function inspect(selected: File, params: Partial<InspectAnalysisExcelBody>) {
    controller.current?.abort()
    const { signal } = (controller.current = new AbortController())
    setBusy(true)
    fail('')
    try {
      const xlsx = await encode(selected, signal)
      signal.throwIfAborted()
      const response = await inspectAnalysisExcel(
        {
          run_id: run,
          node_id: node,
          xlsx,
          ...params,
        },
        { signal, cache: 'no-store' },
      )
      if (signal.aborted) return
      if (response.status !== 200) throw new Error('无法解析表格文件')
      const data = response.data
      if (data.detected_format === 'csv' || data.detected_format === 'xlsx') {
        setDetectedFormat(data.detected_format)
      }
      if (!params.sheet) {
        const first = data.sheets[0]
        if (!first) throw new PreflightError('没有可见的工作表')
        setSheets(data.sheets)
        setSheet(first)
        // 选中文件后自动立即读取首张工作表的表头与前 15 行预览网格，省去一次多余点击
        const detail = await inspectAnalysisExcel(
          {
            run_id: run,
            node_id: node,
            xlsx,
            ...currentStructure({ sheet: first, header: 1, headerEnd: 1, dataStart: undefined }),
          },
          { signal, cache: 'no-store' },
        )
        if (controller.current.signal !== signal || controller.current.signal.aborted) return
        if (detail.status !== 200) throw new Error('无法读取表格结构')
        const d = detail.data
        if (d.detected_format === 'csv' || d.detected_format === 'xlsx') {
          setDetectedFormat(d.detected_format)
        }
        setColumns(d.columns)
        setHeaders(d.headers ?? [])
        setEditableColumns(
          suggestionsToEditable(d.suggested_columns ?? [], dialogMode === 'run' ? expectedColumns : undefined),
        )
        setGrid(d.grid ?? [])
        setMergedSpans(d.merged_spans ?? [])
        setTotalRows(d.total_rows ?? 0)
        setHeaderWarning(d.header_warning ?? null)
        setStructureDirty(false)
      } else if (!params.selected_columns?.length) {
        if (!data.columns.length) {
          throw new PreflightError('当前表头行未读取到有效列，请调整表头行号后重试。')
        }
        setColumns(data.columns)
        setHeaders(data.headers ?? [])
        setEditableColumns(
          suggestionsToEditable(data.suggested_columns ?? [], dialogMode === 'run' ? expectedColumns : undefined),
        )
        setGrid(data.grid ?? [])
        setMergedSpans(data.merged_spans ?? [])
        setTotalRows(data.total_rows ?? 0)
        setHeaderWarning(data.header_warning ?? null)
        setStructureDirty(false)
      } else if (data.ticket) {
        if (data.columns.length) setColumns(data.columns)
        if (data.headers?.length) setHeaders(data.headers)
        setTotalRows(data.total_rows ?? data.count ?? 0)
        setHeaderWarning(null)
        setStructureDirty(false)
        setPreview({ data, issuedAt: nowMs() })
      } else {
        throw new PreflightError('缺少本次运行凭据')
      }
    } catch (cause) {
      if (!signal.aborted)
        fail(
          cause instanceof ApiError || cause instanceof PreflightError
            ? cause.message
            : '无法核对表格文件，请重新选择文件。',
        )
    } finally {
      if (!signal.aborted) setBusy(false)
    }
  }

  function pick(files: FileList | null) {
    const selected = files?.[0]
    if (!selected) return
    clearStructure()
    setSheets([])
    setSheet('')
    setHeader(1)
    setHeaderEnd(1)
    setDataStart(null)
    setSkipTailRows(0)
    setFile(undefined)
    if (!ACCEPTED_NAME_PATTERN.test(selected.name) || selected.size === 0 || selected.size > 2 * 1024 ** 2) {
      fail('请选择非空且不超过 2 MiB 的 .xlsx、.csv 或 .tsv 文件。')
      return
    }
    setFile(selected)
    void inspect(selected, {})
  }

  const applyReusable = () => {
    if (!reusableBinding || busy) return
    fail('')
    setPreview(undefined)
    setFile(reusableBinding.file)
    setSheets([reusableBinding.sheet])
    setSheet(reusableBinding.sheet)
    setHeader(reusableBinding.header)
    setHeaderEnd(reusableBinding.headerEnd)
    setHeaderSeparator(reusableBinding.headerSeparator)
    setDataStart(reusableBinding.dataStart ?? null)
    setSkipTailRows(reusableBinding.skipTailRows)
    setFillMergedCells(reusableBinding.fillMergedCells)
    setIgnoreHidden(reusableBinding.ignoreHidden)
    setFormulaErrorsAsNull(reusableBinding.formulaErrorsAsNull)
    setEditableColumns(
      reusableBinding.selectedColumns.map((col) => ({
        index: col.index,
        letter: String(col.index),
        header: col.name,
        included: true,
        name: col.name,
        kind: col.kind,
        dataType: col.kind === 'measure' ? '数值' : '文本',
      })),
    )
    setStructureDirty(false)
    setHeaderWarning(null)
    void inspect(reusableBinding.file, {
      ...buildStructurePayload(reusableBinding),
      selected_columns: reusableBinding.selectedColumns.map((col) => ({
        index: col.index,
        name: col.name,
        kind: col.kind,
      })),
    })
  }

  const refreshStructure = (overrides?: Partial<Parameters<typeof buildStructurePayload>[0]>) => {
    if (busy || !file || !sheet) return
    setPreview(undefined)
    void inspect(file, currentStructure(overrides))
  }

  const submit = () => {
    if (busy || deadlineExpired || !file || !header || !sheet) return
    if (preview?.data.ticket && !structureDirty) {
      finish({
        ticket: preview.data.ticket,
        issuedAt: preview.issuedAt,
        binding: {
          nodeId: node,
          file,
          sheet,
          header: effectiveHeader,
          headerEnd: effectiveHeaderEnd,
          headerSeparator,
          dataStart: dataStart !== null && dataStart > effectiveHeaderEnd ? dataStart : undefined,
          skipTailRows: effectiveSkipTail,
          fillMergedCells,
          ignoreHidden,
          formulaErrorsAsNull,
          selectedColumns: chosenColumns.map((col) => ({
            index: col.index,
            name: col.name.trim(),
            kind: col.kind,
          })),
        },
      })
    } else if (!editableColumns.length || structureDirty) {
      void inspect(file, currentStructure())
    } else {
      void inspect(file, {
        ...currentStructure(),
        selected_columns: chosenColumns.map((col) => ({
          index: col.index,
          name: col.name.trim(),
          kind: col.kind,
        })),
      })
    }
  }

  const hasMultiRowHeader = effectiveHeaderEnd > effectiveHeader
  const previewFieldNames = chosenColumns.map((c) => c.name.trim())

  return (
    <Dialog
      large
      title={`本地表格输入 · ${nodeLabel}`}
      close={() => {
        controller.current?.abort()
        finish(null)
      }}
      action={
        preview && !structureDirty
          ? dialogMode === 'configure'
            ? '确认并挂载'
            : index + 1 === total
              ? '确认并运行'
              : '确认并选择下一份'
          : !editableColumns.length || structureDirty
            ? '读取表头'
            : '核对并预览'
      }
      disabled={
        busy || deadlineExpired || !sheet || !header || (editableColumns.length > 0 && !structureDirty && !columnsReady)
      }
      submit={submit}
      error={error}
    >
      <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-separator bg-surface-secondary/50 px-3 py-2">
        <ol aria-label="表格预检进度" className="flex flex-wrap items-center gap-2 text-xs">
          {steps.map((stepLabel, stepIdx) => {
            const stepNo = stepIdx + 1
            const done = stepNo < currentStep || (stepNo === 3 && Boolean(preview))
            const active = stepNo === currentStep
            return (
              <li key={stepLabel} className="flex items-center gap-1.5">
                <span
                  className={`flex size-5 items-center justify-center rounded-full text-[11px] font-semibold tabular-nums ${
                    done
                      ? 'bg-success-soft text-success-soft-foreground'
                      : active
                        ? 'bg-accent text-accent-foreground'
                        : 'bg-surface text-muted'
                  }`}
                >
                  {done ? <Check size={11} aria-hidden /> : stepNo}
                </span>
                <span className={active ? 'font-semibold text-foreground' : 'text-muted'}>{stepLabel}</span>
              </li>
            )
          })}
        </ol>
        {countdownText !== null && (
          <Chip
            size="sm"
            variant="soft"
            color={remainingSeconds !== null && remainingSeconds < 60 ? 'warning' : 'default'}
            className="shrink-0 tabular-nums"
          >
            <Clock size={12} className="me-1 inline" aria-hidden />
            凭据剩余 {countdownText}
          </Chip>
        )}
      </div>

      <div className="grid gap-1 text-xs text-muted">
        <p>
          节点 {nodeLabel} · 第 {formatNumber(index + 1)} 份，共 {formatNumber(total)} 份
        </p>
        <p>
          直接读取本地 .xlsx、.csv 或 .tsv（不超过 2
          MiB，自动识别中英文字段名、超链接纯文本、公式静态值、多行合并表头与合并单元格）。文件仅暂存于浏览器内存，服务端零落盘，不写入持久数据集或缓存；如需长期复用和批次追加，请前往「数据集」显式保存为持久文件数据集。
        </p>
      </div>

      <div className="flex min-w-0 flex-wrap items-center gap-2">
        <FileTrigger acceptedFileTypes={ACCEPTED_FILE_TYPES} onSelect={pick}>
          <Button variant="outline" isDisabled={busy}>
            {file ? '重新选择' : '选择表格文件 (.xlsx / .csv)'}
          </Button>
        </FileTrigger>
        {!file && reusableBinding && (
          <Button size="sm" variant="secondary" isDisabled={busy} onPress={applyReusable}>
            沿用测试文件（{reusableBinding.file.name}）
          </Button>
        )}
        <span className="truncate text-sm text-foreground">{file?.name}</span>
        {file && !!columns.length && (
          <Chip size="sm" variant="soft" color="default" className="tabular-nums">
            {detectedFormat.toUpperCase()} · {formatNumber(columns.length)} 列 · {formatNumber(totalRows)} 行
          </Chip>
        )}
      </div>

      {!!sheets.length && (
        <div className="grid gap-2.5 rounded-md border border-separator bg-surface-secondary/30 p-3">
          <div className="grid min-w-0 gap-3 sm:grid-cols-3">
            <ProSelect
              label="工作表"
              value={sheet}
              options={sheets.map((label) => ({ label, value: label }))}
              disabled={busy}
              onChange={(value) => {
                clearStructure()
                setSheet(value)
                if (file)
                  void inspect(file, currentStructure({ sheet: value, header: 1, headerEnd: 1, dataStart: undefined }))
              }}
            />
            <ProNumberInput
              label="表头起始行"
              value={header}
              min={1}
              max={100}
              disabled={busy}
              onChange={(value) => {
                setHeader(value)
                if (value !== null && (headerEnd === null || headerEnd < value)) {
                  setHeaderEnd(value)
                }
                markStructureChanged()
              }}
            />
            <ProNumberInput
              label="表头结束行（多行表头）"
              value={headerEnd}
              min={effectiveHeader}
              max={100}
              disabled={busy}
              onChange={(value) => {
                setHeaderEnd(value)
                markStructureChanged()
              }}
            />
          </div>

          <div className="flex flex-wrap items-center justify-between gap-2">
            <button
              type="button"
              className="inline-flex items-center gap-1 text-xs font-medium text-muted transition-colors hover:text-foreground"
              onClick={() => {
                setAdvancedOpen((v) => !v)
              }}
            >
              {advancedOpen ? <ChevronDown size={14} aria-hidden /> : <ChevronRight size={14} aria-hidden />}
              高级表结构设置（数据起始行、跳过末尾合计行、合并单元格与隐藏行列）
            </button>
            {structureDirty && (
              <Button
                size="sm"
                variant="secondary"
                isDisabled={busy || !file || !sheet}
                onPress={() => {
                  refreshStructure()
                }}
              >
                <RefreshCw size={12} aria-hidden />
                应用结构并刷新表头
              </Button>
            )}
          </div>

          {advancedOpen && (
            <div className="grid gap-3 border-t border-separator/70 pt-2.5">
              <div className="grid min-w-0 gap-3 sm:grid-cols-3">
                <ProNumberInput
                  label="数据起始行（留空默认紧跟表头）"
                  value={dataStart}
                  min={effectiveHeaderEnd + 1}
                  max={200}
                  disabled={busy}
                  onChange={(value) => {
                    setDataStart(value)
                    markStructureChanged()
                  }}
                />
                <ProNumberInput
                  label="跳过末尾行数（如合计行）"
                  value={skipTailRows}
                  min={0}
                  max={50}
                  disabled={busy}
                  onChange={(value) => {
                    setSkipTailRows(value)
                    markStructureChanged()
                  }}
                />
                {hasMultiRowHeader && (
                  <ProSelect
                    label="多行表头拼接符"
                    value={headerSeparator}
                    options={[
                      { value: '_', label: '下划线（_）' },
                      { value: ' / ', label: '斜杠（ / ）' },
                      { value: '-', label: '短横线（-）' },
                    ]}
                    disabled={busy}
                    onChange={(value) => {
                      setHeaderSeparator(value)
                      markStructureChanged()
                    }}
                  />
                )}
              </div>
              <div className="flex flex-wrap items-center gap-x-5 gap-y-2">
                <ProCheckbox
                  label="数据区合并单元格向下填充"
                  checked={fillMergedCells}
                  disabled={busy}
                  onChange={(checked) => {
                    setFillMergedCells(checked)
                    markStructureChanged()
                  }}
                />
                <ProCheckbox
                  label="忽略隐藏行与隐藏列"
                  checked={ignoreHidden}
                  disabled={busy}
                  onChange={(checked) => {
                    setIgnoreHidden(checked)
                    markStructureChanged()
                  }}
                />
                <ProCheckbox
                  label="公式错误值（如 #DIV/0!）转为空值"
                  checked={formulaErrorsAsNull}
                  disabled={busy}
                  onChange={(checked) => {
                    setFormulaErrorsAsNull(checked)
                    markStructureChanged()
                  }}
                />
              </div>
            </div>
          )}
        </div>
      )}

      {headerWarning && (
        <div
          role="alert"
          className="flex items-start gap-2 rounded-md border border-warning/40 bg-warning-soft/70 px-3 py-2 text-xs text-warning-soft-foreground"
        >
          <AlertTriangle size={14} className="mt-0.5 shrink-0" aria-hidden />
          <span>{headerWarning}</span>
        </div>
      )}

      {grid.length > 0 && !preview && (
        <div className="grid gap-1.5">
          <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-muted">
            <span>
              原始表结构预览（前 {formatNumber(grid.length)} 行
              {mergedSpans.length > 0 ? ` · 检测到 ${formatNumber(mergedSpans.length)} 处合并单元格` : ''}）
            </span>
            <span>点击行号可快速设为表头起始行</span>
          </div>
          <div className="max-h-48 overflow-auto rounded-md border border-separator bg-surface">
            <table className="w-full border-collapse text-start text-xs tabular-nums" aria-label="原始表结构预览">
              <thead className="sticky top-0 z-10 bg-surface-secondary">
                <tr>
                  <th scope="col" className="w-16 border-e border-b border-separator px-2 py-1.5 text-start text-muted">
                    行号
                  </th>
                  {columns.map((colLetter, colIdx) => (
                    <th
                      scope="col"
                      key={colLetter}
                      className="max-w-44 truncate border-e border-b border-separator px-2 py-1.5 text-start font-medium text-foreground last:border-e-0"
                      title={headers[colIdx] ? `${colLetter} · ${headers[colIdx]}` : `${colLetter} 列`}
                    >
                      <span className="me-1 font-mono text-muted">{colLetter}</span>
                      <span>{headers[colIdx] || '（空表头）'}</span>
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {grid.map((row) => {
                  const isHeaderRow = row.row_number >= effectiveHeader && row.row_number <= effectiveHeaderEnd
                  const isSkippedRow = !isHeaderRow && row.row_number < effectiveDataStart
                  return (
                    <tr
                      key={row.row_number}
                      className={
                        isHeaderRow
                          ? 'bg-accent/10 font-medium text-foreground'
                          : isSkippedRow
                            ? 'bg-surface-secondary/50 text-muted'
                            : 'bg-surface text-foreground'
                      }
                    >
                      <td className="border-e border-t border-separator px-2 py-1 whitespace-nowrap">
                        <button
                          type="button"
                          disabled={busy}
                          title={`将第 ${formatNumber(row.row_number)} 行设为表头起始行并刷新`}
                          className="inline-flex items-center gap-1 font-mono text-[11px] text-link hover:underline"
                          onClick={() => {
                            const nextEnd = Math.max(row.row_number, effectiveHeaderEnd)
                            setHeader(row.row_number)
                            if (headerEnd === null || headerEnd < row.row_number) setHeaderEnd(row.row_number)
                            setDataStart(null)
                            refreshStructure({
                              header: row.row_number,
                              headerEnd: headerEnd === null || headerEnd < row.row_number ? row.row_number : nextEnd,
                              dataStart: undefined,
                            })
                          }}
                        >
                          <span>{row.row_number}</span>
                          {isHeaderRow && (
                            <span className="rounded bg-accent px-1 text-[10px] text-accent-foreground">表头</span>
                          )}
                          {isSkippedRow && (
                            <span className="rounded bg-surface-secondary px-1 text-[10px] text-muted">跳过</span>
                          )}
                        </button>
                      </td>
                      {row.cells.map((cell, cIdx) => (
                        <td
                          key={cIdx}
                          className={`max-w-44 truncate border-e border-t border-separator px-2 py-1 last:border-e-0 ${
                            isSkippedRow ? 'line-through opacity-70' : ''
                          }`}
                          title={cell}
                        >
                          {cell || <span className="text-muted/50">—</span>}
                        </td>
                      ))}
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {editableColumns.length > 0 && !preview && (
        <div className="grid gap-1.5">
          <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
            <span className="font-medium text-foreground">
              确认保留列与字段类型（已选 {formatNumber(chosenColumns.length)} / {formatNumber(editableColumns.length)}{' '}
              列）
            </span>
            <span className="text-muted">直接支持中英文字段名，可按需取消勾选或调整维度/度量</span>
          </div>
          <div className="max-h-56 overflow-auto rounded-md border border-separator bg-surface">
            <table className="w-full border-collapse text-start text-xs" aria-label="列结构配置">
              <thead className="sticky top-0 z-10 bg-surface-secondary text-muted">
                <tr>
                  <th scope="col" className="w-12 border-b border-separator px-2 py-1.5 text-start">
                    保留
                  </th>
                  <th scope="col" className="border-b border-separator px-2 py-1.5 text-start">
                    原表列
                  </th>
                  <th scope="col" className="border-b border-separator px-2 py-1.5 text-start">
                    输出字段名（中英文）
                  </th>
                  <th scope="col" className="w-32 border-b border-separator px-2 py-1.5 text-start">
                    字段分类
                  </th>
                </tr>
              </thead>
              <tbody>
                {editableColumns.map((col) => (
                  <tr key={col.index} className="border-t border-separator">
                    <td className="px-2 py-1.5">
                      <ProCheckbox
                        aria-label={`保留列 ${col.header || col.letter}`}
                        checked={col.included}
                        disabled={busy}
                        onChange={(checked) => {
                          fail('')
                          setPreview(undefined)
                          setEditableColumns((prev) =>
                            prev.map((item) => (item.index === col.index ? { ...item, included: checked } : item)),
                          )
                        }}
                      />
                    </td>
                    <td className="max-w-40 truncate px-2 py-1.5 text-muted" title={`${col.letter} · ${col.header}`}>
                      <span className="me-1 font-mono">{col.letter}</span>
                      <span>{col.header || '（空表头）'}</span>
                    </td>
                    <td className="px-2 py-1">
                      <Input
                        aria-label={`第 ${formatNumber(col.index)} 列字段名`}
                        value={col.name}
                        disabled={busy || !col.included}
                        maxLength={63}
                        className="h-7 text-xs"
                        onChange={(e) => {
                          const nextName = e.target.value
                          fail('')
                          setPreview(undefined)
                          setEditableColumns((prev) =>
                            prev.map((item) => (item.index === col.index ? { ...item, name: nextName } : item)),
                          )
                        }}
                      />
                    </td>
                    <td className="px-2 py-1">
                      <ProSelect
                        aria-label={`第 ${formatNumber(col.index)} 列分类`}
                        value={col.kind}
                        disabled={busy || !col.included}
                        options={[
                          { value: 'dimension', label: '维度（文本）' },
                          { value: 'measure', label: '度量（数值）' },
                        ]}
                        onChange={(value) => {
                          if (value !== 'dimension' && value !== 'measure') return
                          fail('')
                          setPreview(undefined)
                          setEditableColumns((prev) =>
                            prev.map((item) => (item.index === col.index ? { ...item, kind: value } : item)),
                          )
                        }}
                      />
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          {chosenColumns.length === 0 && (
            <p role="alert" className="text-xs text-danger">
              请至少保留一列。
            </p>
          )}
          {invalidNameCol && (
            <p role="alert" className="text-xs text-danger">
              字段名「{invalidNameCol.name}」无效：须以中文字或英文字母开头，仅可包含中英文、数字和下划线。
            </p>
          )}
          {duplicateNames && (
            <p role="alert" className="text-xs text-danger">
              保留列的输出字段名不能重复，请修改重名列。
            </p>
          )}
          {missingExpected.length > 0 && (
            <p role="alert" className="text-xs text-danger">
              当前画布需要以下字段及类型：
              {missingExpected.map(([k, t]) => `${k}（${t === 'measure' ? '度量' : '维度'}）`).join('、')}。
            </p>
          )}
          {extraExpected.length > 0 && (
            <p role="alert" className="text-xs text-danger">
              正式运行需与画布已保存列结构一致，请取消勾选多余列：{extraExpected.map((c) => c.name).join('、')}。
            </p>
          )}
        </div>
      )}

      {busy && <p role="status">正在核对表格文件…</p>}

      {preview && (
        <>
          <p role="status" className="text-xs text-foreground">
            已核对 {formatNumber(preview.data.count)} 行，预览前 {formatNumber(preview.data.rows?.length)} 行。请在 4
            分钟内确认。
          </p>
          <div className="overflow-auto rounded-md border border-separator">
            <table className="w-full text-start text-sm tabular-nums" aria-label="授权数据预览">
              <thead className="bg-surface-secondary">
                <tr>
                  {previewFieldNames.map((field) => (
                    <th scope="col" key={field} className="p-2 text-start whitespace-nowrap">
                      {field}
                      {preview.data.types?.[field] ? ` · ${formatDataType(preview.data.types[field])}` : ''}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {preview.data.rows?.map((row, i) => (
                  <tr key={i} className="border-t border-separator">
                    {previewFieldNames.map((field) => {
                      const value = row[field]
                      return (
                        <td className="max-w-60 truncate p-2" key={field}>
                          {typeof value === 'number' ? formatNumber(value) : String(value ?? '—')}
                        </td>
                      )
                    })}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </>
      )}
    </Dialog>
  )
}
