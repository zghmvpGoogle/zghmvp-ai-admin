import { Button, Chip, Input, Modal, TextArea } from '@heroui/react'
import {
  ChevronLeft,
  ChevronRight,
  ClipboardPaste,
  Database,
  FileSpreadsheet,
  Plus,
  ShieldCheck,
  Table2,
  Trash2,
} from 'lucide-react'
import { useEffect, useMemo, useRef, useState } from 'react'
import type { AnalysisProjectItem, FileColumnSelection } from '@/api/generated/model'
import { createAnalysisFileDataset, inspectAnalysisExcel } from '@/api/generated/react-query/analysis/analysis'
import { ProCheckbox } from '@/components/common/ProCheckbox'
import { ProSelect } from '@/components/common/ProSelect'
import { ApiError } from '@/lib/api-client'
import { formatNumber } from '@/lib/format'
import type { CachedExcelBinding, SelectedExcelColumn } from './ExcelPreflight'

export const MAX_MANUAL_COLS = 64
export const MAX_MANUAL_ROWS = 2000
const GRID_PAGE_SIZE = 50
const FIELD_NAME_RE = /^[a-zA-Z\u4e00-\u9fff][a-zA-Z0-9_\u4e00-\u9fff]{0,62}$/

export type TabularPasteResult = { ok: true; matrix: string[][] } | { ok: false; error: string }

function detectDelimiter(normalized: string): '\t' | ',' {
  let inQuotes = false
  for (let i = 0; i < normalized.length; i += 1) {
    const ch = normalized.charAt(i)
    if (inQuotes) {
      if (ch === '"') {
        if (i + 1 < normalized.length && normalized.charAt(i + 1) === '"') {
          i += 1
          continue
        }
        inQuotes = false
      }
      continue
    }
    if (ch === '"') {
      inQuotes = true
      continue
    }
    if (ch === '\t') return '\t'
    if (ch === '\n') break
  }
  return ','
}

/**
 * 严格解析剪贴板粘贴的 TSV（Excel / WPS / 电子表格默认格式）或 RFC-4180 CSV 文本为二维单元格矩阵。
 * - 支持引号包裹字段、字段内换行与双引号转义 `""`
 * - 拒绝未闭合双引号，绝不静默容错损坏数据
 * - 超出 2,000 行或 64 列时整体拒绝并返回具体上限说明，绝不静默截断丢数据
 */
export function parseTabularPaste(rawText: string): TabularPasteResult {
  const normalized = rawText.replace(/\r\n/g, '\n').replace(/\r/g, '\n')
  if (!normalized.trim()) {
    return { ok: false, error: '剪贴板中没有可解析的表格内容' }
  }
  const delimiter = detectDelimiter(normalized)

  const rows: string[][] = []
  let row: string[] = []
  let cell = ''
  let inQuotes = false
  let cellStarted = false
  let i = 0

  const checkWidth = (colCount: number): TabularPasteResult | null => {
    if (colCount > MAX_MANUAL_COLS) {
      return {
        ok: false,
        error: `粘贴列数超过手工表上限（最多支持 ${formatNumber(MAX_MANUAL_COLS)} 列，当前粘贴至少 ${formatNumber(colCount)} 列），已保留原表未修改，请精简列数或改用文件上传`,
      }
    }
    return null
  }

  while (i < normalized.length) {
    const ch = normalized.charAt(i)
    if (inQuotes) {
      if (ch === '"') {
        if (i + 1 < normalized.length && normalized.charAt(i + 1) === '"') {
          cell += '"'
          i += 2
          continue
        }
        inQuotes = false
        i += 1
        continue
      }
      cell += ch
      i += 1
      continue
    }
    if (ch === '"' && !cellStarted) {
      inQuotes = true
      cellStarted = true
      i += 1
      continue
    }
    if (ch === delimiter) {
      row.push(cell)
      const widthErr = checkWidth(row.length)
      if (widthErr) return widthErr
      cell = ''
      cellStarted = false
      i += 1
      continue
    }
    if (ch === '\n') {
      row.push(cell)
      const widthErr = checkWidth(row.length)
      if (widthErr) return widthErr
      rows.push(row)
      row = []
      cell = ''
      cellStarted = false
      i += 1
      continue
    }
    cell += ch
    cellStarted = true
    i += 1
  }

  if (inQuotes) {
    return { ok: false, error: '粘贴内容包含未闭合的双引号，请检查单元格引号配对后重试（原表未修改）' }
  }
  if (cellStarted || row.length > 0) {
    row.push(cell)
    const widthErr = checkWidth(row.length)
    if (widthErr) return widthErr
    rows.push(row)
  }

  // 仅去掉末尾附带的纯空行（例如 Excel 复制末尾自带的换行符）
  while (rows.length > 0 && rows[rows.length - 1]?.every((v) => v.trim() === '')) {
    rows.pop()
  }
  if (rows.length === 0) {
    return { ok: false, error: '剪贴板中没有可解析的表格内容' }
  }

  const width = Math.max(1, ...rows.map((r) => r.length))
  const widthErr = checkWidth(width)
  if (widthErr) return widthErr

  if (rows.length > MAX_MANUAL_ROWS) {
    return {
      ok: false,
      error: `粘贴行数超过手工表上限（最多支持 ${formatNumber(MAX_MANUAL_ROWS)} 行，当前粘贴 ${formatNumber(rows.length)} 行），已保留原表未修改，请分批处理或改用文件上传`,
    }
  }

  return {
    ok: true,
    matrix: rows.map((r) => {
      const padded = [...r]
      while (padded.length < width) padded.push('')
      return padded
    }),
  }
}

function escapeCsvCell(value: string): string {
  if (/[",\n\r]/.test(value)) {
    return `"${value.replace(/"/g, '""')}"`
  }
  return value
}

/**
 * 将表头与单元格矩阵序列化为标准 RFC-4180 UTF-8 CSV 文本（自动剔除末尾纯空占位行）。
 */
export function serializeGridToCsv(headers: readonly string[], rows: readonly (readonly string[])[]): string {
  const colCount = headers.length
  const cleanedHeaders = headers.map((h, idx) => h.trim() || `列_${String(idx + 1)}`)
  const normalizedRows = rows.map((r) => Array.from({ length: colCount }, (_, idx) => r[idx] ?? ''))
  let lastNonEmpty = normalizedRows.length - 1
  while (lastNonEmpty >= 0 && normalizedRows[lastNonEmpty]?.every((c) => c.trim() === '')) {
    lastNonEmpty -= 1
  }
  const effectiveRows = lastNonEmpty >= 0 ? normalizedRows.slice(0, lastNonEmpty + 1) : []
  const lines = [
    cleanedHeaders.map(escapeCsvCell).join(','),
    ...effectiveRows.map((r) => r.map(escapeCsvCell).join(',')),
  ]
  return `${lines.join('\n')}\n`
}

function utf8ToBase64(text: string): string {
  const bytes = new TextEncoder().encode(text)
  let binary = ''
  for (let i = 0; i < bytes.length; i += 1) {
    binary += String.fromCharCode(bytes[i] ?? 0)
  }
  return btoa(binary)
}

interface InspectedColumn {
  index: number
  header: string
  included: boolean
  name: string
  kind: 'dimension' | 'measure'
  dataType: '数值' | '文本'
}

interface InspectedManualTable {
  file: File
  base64: string
  sheet: string
  rowCount: number
  columns: InspectedColumn[]
}

export type ManualTableDestination = 'temp' | 'persistent'

export interface ManualTableBuilderModalProps {
  open: boolean
  /** 租户/画布会话上下文键；切换租户或画布时立即中止并废弃所有在途异步回调 */
  scopeKey?: string
  /** 是否允许绑定为画布零落盘临时表（画布内开启，数据集管理页关闭） */
  allowTemp: boolean
  /** 是否允许显式保存为可复用持久文件数据集（受 analysis:dataset:manage 权限控制） */
  allowPersistent: boolean
  defaultDestination?: ManualTableDestination
  /** 可选：当前绑定的临时表格节点名称（用于标题提示） */
  targetNodeLabel?: string
  projects?: AnalysisProjectItem[]
  defaultProjectId?: string | null
  onClose: () => void
  onBindTemp?: (binding: CachedExcelBinding, columns: Record<string, 'dimension' | 'measure'>) => void
  onCreatedDataset?: (created: { id: string; name: string; columns: Record<string, 'dimension' | 'measure'> }) => void
}

const DEFAULT_HEADERS = ['类别', '指标名称', '数值']
const DEFAULT_ROWS: string[][] = [
  ['华东', '销售额', '120'],
  ['华北', '销售额', '95'],
  ['华南', '销售额', '148'],
]

export function ManualTableBuilderModal({
  open,
  scopeKey = 'default',
  allowTemp,
  allowPersistent,
  defaultDestination,
  targetNodeLabel,
  projects = [],
  defaultProjectId = null,
  onClose,
  onBindTemp,
  onCreatedDataset,
}: ManualTableBuilderModalProps) {
  const initialMode: ManualTableDestination =
    defaultDestination === 'persistent' && allowPersistent
      ? 'persistent'
      : defaultDestination === 'temp' && allowTemp
        ? 'temp'
        : allowTemp
          ? 'temp'
          : 'persistent'

  const [headers, setHeaders] = useState<string[]>(DEFAULT_HEADERS)
  const [rows, setRows] = useState<string[][]>(DEFAULT_ROWS)
  const [page, setPage] = useState(1)
  const [pasteBoxOpen, setPasteBoxOpen] = useState(false)
  const [pasteDraft, setPasteDraft] = useState('')
  const [firstRowAsHeader, setFirstRowAsHeader] = useState(true)

  const [destination, setDestination] = useState<ManualTableDestination>(initialMode)
  const [tableName, setTableName] = useState('手工数据表')
  const [batchLabel, setBatchLabel] = useState('手工录入 1')
  const [projectId, setProjectId] = useState(defaultProjectId ?? '')

  const [inspecting, setInspecting] = useState(false)
  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState('')
  const [inspected, setInspected] = useState<InspectedManualTable | null>(null)
  const currentContextKey = `${String(open)}:${scopeKey}`
  const [trackedContextKey, setTrackedContextKey] = useState(currentContextKey)

  if (trackedContextKey !== currentContextKey) {
    setTrackedContextKey(currentContextKey)
    setInspecting(false)
    setSubmitting(false)
    setInspected(null)
    setError('')
  }

  const mountedRef = useRef(true)
  const generationRef = useRef(0)
  const abortRef = useRef<AbortController | null>(null)

  const cancelInFlight = () => {
    generationRef.current += 1
    abortRef.current?.abort()
    abortRef.current = null
  }

  useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
      generationRef.current += 1
      abortRef.current?.abort()
      abortRef.current = null
    }
  }, [])

  // 关闭弹窗或切换租户/画布上下文时立即中止并废弃所有在途校验与提交回调
  useEffect(() => {
    generationRef.current += 1
    abortRef.current?.abort()
    abortRef.current = null
  }, [open, scopeKey])

  const nonEmptyRowCount = useMemo(() => rows.filter((r) => r.some((cell) => cell.trim() !== '')).length, [rows])
  const totalPages = Math.max(1, Math.ceil(rows.length / GRID_PAGE_SIZE))
  const safePage = Math.min(page, totalPages)
  const pageStartIndex = (safePage - 1) * GRID_PAGE_SIZE
  const visibleRows = useMemo(() => rows.slice(pageStartIndex, pageStartIndex + GRID_PAGE_SIZE), [rows, pageStartIndex])

  if (!open) return null

  const invalidateInspection = () => {
    cancelInFlight()
    setInspecting(false)
    setSubmitting(false)
    setInspected(null)
    setError('')
  }

  const handleClose = () => {
    cancelInFlight()
    onClose()
  }

  function applyPastedText(rawText: string, startRow = 0, startCol = 0, replaceAll = false) {
    const parsed = parseTabularPaste(rawText)
    if (!parsed.ok) {
      setError(parsed.error)
      return
    }
    const matrix = parsed.matrix
    const matrixRows = matrix.length
    const matrixCols = matrix[0]?.length ?? 0

    if (replaceAll) {
      const dataRows = firstRowAsHeader && matrixRows >= 2 ? matrix.slice(1) : matrix
      if (dataRows.length > MAX_MANUAL_ROWS || matrixCols > MAX_MANUAL_COLS) {
        setError(
          `粘贴尺寸超过手工表上限（最多支持 ${formatNumber(MAX_MANUAL_ROWS)} 行 × ${formatNumber(MAX_MANUAL_COLS)} 列，本次为 ${formatNumber(dataRows.length)} 行 × ${formatNumber(matrixCols)} 列），已保留原表未修改`,
        )
        return
      }
      invalidateInspection()
      if (firstRowAsHeader && matrixRows >= 2) {
        const nextHeaders = matrix[0]?.map((h, idx) => h.trim() || `列_${String(idx + 1)}`) ?? []
        setHeaders(nextHeaders)
        setRows(dataRows)
      } else {
        const nextHeaders = Array.from({ length: matrixCols }, (_, idx) => headers[idx] ?? `列_${String(idx + 1)}`)
        setHeaders(nextHeaders)
        setRows(dataRows)
      }
      setPage(1)
      setPasteDraft('')
      setPasteBoxOpen(false)
      return
    }

    const neededCols = Math.max(headers.length, startCol + matrixCols)
    const neededRows = Math.max(rows.length, startRow + matrixRows)
    if (neededRows > MAX_MANUAL_ROWS || neededCols > MAX_MANUAL_COLS) {
      setError(
        `从第 ${formatNumber(startRow + 1)} 行第 ${formatNumber(startCol + 1)} 列粘贴后将达到 ${formatNumber(neededRows)} 行 × ${formatNumber(neededCols)} 列，超过手工表上限（最多 ${formatNumber(MAX_MANUAL_ROWS)} 行 × ${formatNumber(MAX_MANUAL_COLS)} 列），已保留原表未修改`,
      )
      return
    }

    invalidateInspection()
    const nextHeaders = Array.from({ length: neededCols }, (_, idx) => headers[idx] ?? `列_${String(idx + 1)}`)
    const nextRows = Array.from({ length: neededRows }, (_, rIdx) =>
      Array.from({ length: neededCols }, (_, cIdx) => rows[rIdx]?.[cIdx] ?? ''),
    )
    for (let r = 0; r < matrixRows; r += 1) {
      const sourceRow = matrix[r] ?? []
      const targetRow = nextRows[startRow + r]
      if (!targetRow) continue
      for (let c = 0; c < sourceRow.length; c += 1) {
        targetRow[startCol + c] = sourceRow[c] ?? ''
      }
    }
    setHeaders(nextHeaders)
    setRows(nextRows)
  }

  async function handleInspectStructure() {
    setError('')
    if (nonEmptyRowCount === 0) {
      setError('请至少录入 1 行有效数据后再校验列结构')
      return
    }
    if (rows.length > MAX_MANUAL_ROWS || headers.length > MAX_MANUAL_COLS) {
      setError(
        `当前表格超出手工表上限（最多 ${formatNumber(MAX_MANUAL_ROWS)} 行 × ${formatNumber(MAX_MANUAL_COLS)} 列）`,
      )
      return
    }
    const trimmedHeaders = headers.map((h) => h.trim())
    if (trimmedHeaders.some((h) => !h)) {
      setError('存在空白列名，请先补全全部列标题')
      return
    }
    if (new Set(trimmedHeaders).size !== trimmedHeaders.length) {
      setError('列名不能重复，请修改重复的列标题')
      return
    }

    const csvText = serializeGridToCsv(trimmedHeaders, rows)
    const safeFileName = `${(tableName.trim() || 'manual_table').replace(/[/\\:*?"<>|]/g, '_')}.csv`
    const file = new File([csvText], safeFileName, { type: 'text/csv;charset=utf-8' })
    if (file.size > 2 * 1024 * 1024) {
      setError('手工表格序列化体积超过 2 MiB 上限，请减少数据行数或拆分为多个批次')
      return
    }

    cancelInFlight()
    const myGen = generationRef.current
    const controller = new AbortController()
    abortRef.current = controller
    const isStale = () => !mountedRef.current || myGen !== generationRef.current || controller.signal.aborted

    setInspecting(true)
    try {
      const base64 = utf8ToBase64(csvText)
      const runId = crypto.randomUUID()
      const first = await inspectAnalysisExcel(
        { run_id: runId, node_id: 'manual_builder', xlsx: base64, file_format: 'csv' },
        { cache: 'no-store', signal: controller.signal },
      )
      if (isStale()) return
      if (first.status !== 200 || !first.data.sheets[0]) {
        throw new Error('后端未能识别手工表格工作表，请检查内容格式')
      }
      const sheet = first.data.sheets[0]
      const second = await inspectAnalysisExcel(
        { run_id: runId, node_id: 'manual_builder', xlsx: base64, sheet, file_format: 'csv' },
        { cache: 'no-store', signal: controller.signal },
      )
      if (isStale()) return
      if (second.status !== 200) {
        throw new Error('后端未能识别列结构，请检查表头与数据')
      }
      const suggestions = second.data.suggested_columns ?? []
      if (suggestions.length === 0) {
        throw new Error('未识别出有效列，请检查表头与数据行')
      }
      setInspected({
        file,
        base64,
        sheet,
        rowCount: second.data.total_rows || nonEmptyRowCount,
        columns: suggestions.map((s) => ({
          index: s.index,
          header: s.header,
          included: true,
          name: s.name,
          kind: s.kind,
          dataType: s.data_type,
        })),
      })
    } catch (err) {
      if (isStale()) return
      setError(err instanceof ApiError ? err.message : err instanceof Error ? err.message : '结构校验失败，请重试')
      setInspected(null)
    } finally {
      if (!isStale()) setInspecting(false)
    }
  }

  async function handleConfirm() {
    if (!inspected) return
    setError('')
    const selected = inspected.columns.filter((c) => c.included)
    if (selected.length === 0) {
      setError('请至少勾选 1 个有效列')
      return
    }
    const names = selected.map((c) => c.name.trim())
    if (names.some((n) => !FIELD_NAME_RE.test(n))) {
      setError('输出字段名须以中英文开头，仅包含中英文、数字或下划线（最多 63 字符）')
      return
    }
    if (new Set(names).size !== names.length) {
      setError('输出字段名不能重复')
      return
    }
    if (destination === 'persistent' && !tableName.trim()) {
      setError('请填写持久文件数据集名称')
      return
    }

    const selectedCols: SelectedExcelColumn[] = selected.map((c) => ({
      index: c.index,
      name: c.name.trim(),
      kind: c.kind,
    }))
    const columnsMap: Record<string, 'dimension' | 'measure'> = Object.fromEntries(
      selectedCols.map((c) => [c.name, c.kind]),
    )

    cancelInFlight()
    const myGen = generationRef.current
    const controller = new AbortController()
    abortRef.current = controller
    const isStale = () => !mountedRef.current || myGen !== generationRef.current || controller.signal.aborted

    setSubmitting(true)
    try {
      if (destination === 'temp') {
        // 先调用统一受控预检接口核验度量列数值合法性与安全规则（零落盘，不写 stored_files，临时单元格绝不入草稿）
        const verifyResp = await inspectAnalysisExcel(
          {
            run_id: crypto.randomUUID(),
            node_id: 'manual_builder_temp',
            xlsx: inspected.base64,
            sheet: inspected.sheet,
            file_format: 'csv',
            selected_columns: selectedCols,
          },
          { cache: 'no-store', signal: controller.signal },
        )
        if (isStale()) return
        if (verifyResp.status !== 200) {
          throw new Error('临时表格校验未通过，请核对度量列数值')
        }
        const binding: CachedExcelBinding = {
          nodeId: '',
          file: inspected.file,
          sheet: inspected.sheet,
          header: 1,
          headerEnd: 1,
          headerSeparator: ' / ',
          skipTailRows: 0,
          fillMergedCells: false,
          ignoreHidden: false,
          formulaErrorsAsNull: true,
          selectedColumns: selectedCols,
        }
        onBindTemp?.(binding, columnsMap)
        onClose()
      } else {
        const payloadCols: FileColumnSelection[] = selectedCols.map((c) => ({
          index: c.index,
          name: c.name,
          kind: c.kind,
        }))
        const resp = await createAnalysisFileDataset(
          {
            name: tableName.trim(),
            batch_label: batchLabel.trim() || '手工录入 1',
            project_id: projectId || null,
            original_filename: inspected.file.name,
            xlsx: inspected.base64,
            sheet: inspected.sheet,
            file_format: 'csv',
            selected_columns: payloadCols,
          },
          { signal: controller.signal },
        )
        if (isStale()) return
        if (resp.status !== 200) {
          throw new Error('保存持久文件数据集失败')
        }
        onCreatedDataset?.({
          id: resp.data.id,
          name: tableName.trim(),
          columns: columnsMap,
        })
        onClose()
      }
    } catch (err) {
      if (isStale()) return
      setError(err instanceof ApiError ? err.message : err instanceof Error ? err.message : '保存失败，请重试')
    } finally {
      if (!isStale()) setSubmitting(false)
    }
  }

  return (
    <Modal.Backdrop
      isOpen={open}
      onOpenChange={(nextOpen) => {
        if (!nextOpen) handleClose()
      }}
    >
      <Modal.Container placement="center" className="p-4 sm:p-6">
        <Modal.Dialog className="flex max-h-[min(88dvh,860px)] w-full max-w-[880px] flex-col overflow-hidden rounded-lg">
          <Modal.Header className="shrink-0">
            <Modal.Heading className="flex items-center gap-2">
              <Table2 size={18} aria-hidden />
              手工建表与剪贴板粘贴
              {targetNodeLabel ? ` · ${targetNodeLabel}` : ''}
            </Modal.Heading>
          </Modal.Header>

          <Modal.Body className="flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto overscroll-contain text-sm">
            {/* 顶部工具条：粘贴表格 + 行列操作 */}
            <section className="grid gap-2.5 rounded-md border border-separator bg-surface-secondary/35 p-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex flex-wrap items-center gap-2">
                  <Chip size="sm" variant="soft" className="tabular-nums">
                    {formatNumber(headers.length)} 列 × {formatNumber(nonEmptyRowCount)} 行有效数据
                  </Chip>
                  <span className="text-xs text-muted">
                    上限 {formatNumber(MAX_MANUAL_ROWS)} 行 × {formatNumber(MAX_MANUAL_COLS)} 列，支持单元格直接粘贴
                    Excel / CSV 区域
                  </span>
                </div>
                <div className="flex flex-wrap items-center gap-1.5">
                  <Button
                    size="sm"
                    variant={pasteBoxOpen ? 'secondary' : 'outline'}
                    onPress={() => {
                      setPasteBoxOpen((prev) => !prev)
                    }}
                  >
                    <ClipboardPaste size={13} aria-hidden />
                    {pasteBoxOpen ? '收起粘贴区' : '从剪贴板批量粘贴'}
                  </Button>
                  <Button
                    size="sm"
                    variant="outline"
                    isDisabled={headers.length >= MAX_MANUAL_COLS}
                    onPress={() => {
                      invalidateInspection()
                      setHeaders((prev) => [...prev, `列_${String(prev.length + 1)}`])
                      setRows((prev) => prev.map((r) => [...r, '']))
                    }}
                  >
                    <Plus size={13} aria-hidden />
                    新增列
                  </Button>
                  <Button
                    size="sm"
                    variant="outline"
                    isDisabled={rows.length >= MAX_MANUAL_ROWS}
                    onPress={() => {
                      invalidateInspection()
                      const nextLength = rows.length + 1
                      setRows((prev) => [...prev, Array.from({ length: headers.length }, () => '')])
                      setPage(Math.max(1, Math.ceil(nextLength / GRID_PAGE_SIZE)))
                    }}
                  >
                    <Plus size={13} aria-hidden />
                    新增行
                  </Button>
                </div>
              </div>

              {pasteBoxOpen && (
                <div className="grid gap-2 rounded-md border border-separator bg-surface p-2.5">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <ProCheckbox label="将首行作为列名" checked={firstRowAsHeader} onChange={setFirstRowAsHeader} />
                    <Button
                      size="sm"
                      variant="primary"
                      isDisabled={!pasteDraft.trim()}
                      onPress={() => {
                        applyPastedText(pasteDraft, 0, 0, true)
                      }}
                    >
                      解析并覆盖网格
                    </Button>
                  </div>
                  <TextArea
                    aria-label="粘贴表格文本（TSV 或 CSV）"
                    rows={4}
                    value={pasteDraft}
                    placeholder={
                      '直接从 Excel 复制粘贴（制表符分隔），或粘贴逗号分隔 CSV，例如：\n城市,门店,单价\n上海,甲店,25.5'
                    }
                    className="w-full font-mono text-xs"
                    onChange={(e) => {
                      setPasteDraft(e.target.value)
                    }}
                  />
                </div>
              )}

              {/* 可编辑单元格网格（按页渲染每页 50 行，大表零卡顿，提交仍包含全量行） */}
              <div className="max-h-64 overflow-auto overscroll-contain rounded-md border border-separator bg-surface">
                <table className="w-full border-collapse text-xs">
                  <thead className="sticky top-0 z-10 bg-surface-secondary">
                    <tr>
                      <th className="w-10 border-e border-b border-separator px-2 py-1.5 text-center font-medium text-muted">
                        #
                      </th>
                      {headers.map((colName, cIdx) => (
                        <th key={cIdx} className="min-w-[130px] border-e border-b border-separator p-1 text-left">
                          <div className="flex items-center gap-1">
                            <Input
                              aria-label={`第 ${String(cIdx + 1)} 列列名`}
                              value={colName}
                              maxLength={63}
                              className="h-7 min-w-0 flex-1 text-xs font-medium"
                              onChange={(e) => {
                                invalidateInspection()
                                const nextVal = e.target.value
                                setHeaders((prev) => prev.map((item, idx) => (idx === cIdx ? nextVal : item)))
                              }}
                            />
                            {headers.length > 1 && (
                              <Button
                                size="sm"
                                variant="ghost"
                                isIconOnly
                                className="size-6 min-w-6 text-muted hover:text-danger"
                                aria-label={`删除列 ${colName || String(cIdx + 1)}`}
                                onPress={() => {
                                  invalidateInspection()
                                  setHeaders((prev) => prev.filter((_, idx) => idx !== cIdx))
                                  setRows((prev) => prev.map((r) => r.filter((_, idx) => idx !== cIdx)))
                                }}
                              >
                                <Trash2 size={12} aria-hidden />
                              </Button>
                            )}
                          </div>
                        </th>
                      ))}
                      <th className="w-10 border-b border-separator px-1.5 py-1.5 text-center font-medium text-muted">
                        操作
                      </th>
                    </tr>
                  </thead>
                  <tbody>
                    {visibleRows.map((row, localIdx) => {
                      const rIdx = pageStartIndex + localIdx
                      return (
                        <tr key={rIdx} className="hover:bg-surface-secondary/30">
                          <td className="border-e border-b border-separator px-2 py-1 text-center text-muted tabular-nums">
                            {formatNumber(rIdx + 1)}
                          </td>
                          {headers.map((colName, cIdx) => (
                            <td key={cIdx} className="border-e border-b border-separator p-1">
                              <Input
                                aria-label={`第 ${String(rIdx + 1)} 行 ${colName || `第 ${String(cIdx + 1)} 列`}`}
                                value={row[cIdx] ?? ''}
                                className="h-7 w-full text-xs"
                                onChange={(e) => {
                                  invalidateInspection()
                                  const nextVal = e.target.value
                                  setRows((prev) =>
                                    prev.map((r, ri) =>
                                      ri === rIdx ? r.map((cell, ci) => (ci === cIdx ? nextVal : cell)) : r,
                                    ),
                                  )
                                }}
                                onPaste={(e) => {
                                  const text = e.clipboardData.getData('text/plain')
                                  if (!text || (!text.includes('\t') && !text.includes('\n') && !text.includes('\r'))) {
                                    return
                                  }
                                  const parsed = parseTabularPaste(text)
                                  if (!parsed.ok) {
                                    e.preventDefault()
                                    setError(parsed.error)
                                    return
                                  }
                                  if (
                                    parsed.matrix.length > 1 ||
                                    (parsed.matrix[0]?.length ?? 0) > 1 ||
                                    parsed.matrix[0]?.[0]?.includes('\n')
                                  ) {
                                    e.preventDefault()
                                    applyPastedText(text, rIdx, cIdx, false)
                                  }
                                }}
                              />
                            </td>
                          ))}
                          <td className="border-b border-separator p-1 text-center">
                            {rows.length > 1 && (
                              <Button
                                size="sm"
                                variant="ghost"
                                isIconOnly
                                className="size-6 min-w-6 text-muted hover:text-danger"
                                aria-label={`删除第 ${String(rIdx + 1)} 行`}
                                onPress={() => {
                                  invalidateInspection()
                                  setRows((prev) => prev.filter((_, idx) => idx !== rIdx))
                                }}
                              >
                                <Trash2 size={12} aria-hidden />
                              </Button>
                            )}
                          </td>
                        </tr>
                      )
                    })}
                  </tbody>
                </table>
              </div>

              {totalPages > 1 && (
                <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-muted tabular-nums">
                  <span>
                    显示第 {formatNumber(pageStartIndex + 1)}–
                    {formatNumber(Math.min(pageStartIndex + GRID_PAGE_SIZE, rows.length))} 行（共{' '}
                    {formatNumber(rows.length)} 行，校验与保存包含全部数据）
                  </span>
                  <div className="flex items-center gap-1">
                    <Button
                      size="sm"
                      variant="ghost"
                      className="h-6 px-2 text-xs"
                      isDisabled={safePage <= 1}
                      onPress={() => {
                        setPage((p) => Math.max(1, p - 1))
                      }}
                    >
                      <ChevronLeft size={12} aria-hidden />
                      上一页
                    </Button>
                    <span>
                      第 {formatNumber(safePage)} / {formatNumber(totalPages)} 页
                    </span>
                    <Button
                      size="sm"
                      variant="ghost"
                      className="h-6 px-2 text-xs"
                      isDisabled={safePage >= totalPages}
                      onPress={() => {
                        setPage((p) => Math.min(totalPages, p + 1))
                      }}
                    >
                      下一页
                      <ChevronRight size={12} aria-hidden />
                    </Button>
                  </div>
                </div>
              )}

              <div className="flex flex-wrap items-center justify-between gap-2">
                <span className="text-xs text-muted">
                  点击下方按钮，将通过统一隔离解析器自动推断数值/文本列类型与安全校验。
                </span>
                <Button
                  size="sm"
                  variant="secondary"
                  isDisabled={inspecting || submitting || nonEmptyRowCount === 0}
                  onPress={() => {
                    void handleInspectStructure()
                  }}
                >
                  <ShieldCheck size={14} aria-hidden />
                  {inspecting ? '正在识别列类型…' : inspected ? '重新校验列结构' : '校验结构并识别列类型'}
                </Button>
              </div>
            </section>

            {/* 结构识别结果与显式落盘选择 */}
            {inspected && (
              <section className="grid gap-3 rounded-md border border-separator p-3">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <h3 className="text-xs font-semibold text-foreground">
                    1. 确认字段角色（已识别 {formatNumber(inspected.columns.length)} 列 ·{' '}
                    {formatNumber(inspected.rowCount)} 行）
                  </h3>
                  <Chip size="sm" variant="soft" color="success">
                    安全解析通过
                  </Chip>
                </div>

                <div className="grid max-h-48 gap-2 overflow-y-auto overscroll-contain pe-1">
                  {inspected.columns.map((col, idx) => (
                    <div
                      key={col.index}
                      className="grid grid-cols-1 items-center gap-2 rounded-sm border border-separator/80 bg-surface-secondary/20 px-2.5 py-1.5 sm:grid-cols-[auto_1fr_auto_140px]"
                    >
                      <ProCheckbox
                        label={col.header}
                        checked={col.included}
                        onChange={(checked) => {
                          setInspected((prev) =>
                            prev
                              ? {
                                  ...prev,
                                  columns: prev.columns.map((c, i) => (i === idx ? { ...c, included: checked } : c)),
                                }
                              : prev,
                          )
                        }}
                      />
                      <Input
                        aria-label={`字段名 ${col.header}`}
                        value={col.name}
                        maxLength={63}
                        className="h-7 text-xs"
                        onChange={(e) => {
                          const nextName = e.target.value
                          setInspected((prev) =>
                            prev
                              ? {
                                  ...prev,
                                  columns: prev.columns.map((c, i) => (i === idx ? { ...c, name: nextName } : c)),
                                }
                              : prev,
                          )
                        }}
                      />
                      <Chip size="sm" variant="soft" color={col.dataType === '数值' ? 'accent' : 'default'}>
                        推断：{col.dataType}
                      </Chip>
                      <ProSelect
                        label={`列 ${col.header} 角色`}
                        value={col.kind}
                        options={[
                          { value: 'dimension', label: '维度（文本/分类）' },
                          { value: 'measure', label: '度量（数值）' },
                        ]}
                        onChange={(nextKind) => {
                          const role = nextKind === 'measure' ? 'measure' : 'dimension'
                          setInspected((prev) =>
                            prev
                              ? {
                                  ...prev,
                                  columns: prev.columns.map((c, i) => (i === idx ? { ...c, kind: role } : c)),
                                }
                              : prev,
                          )
                        }}
                      />
                    </div>
                  ))}
                </div>

                {/* 明确区分零落盘临时分析 vs 持久化文件数据集（ADR 0022） */}
                <div className="grid gap-2 border-t border-separator pt-3">
                  <h3 className="text-xs font-semibold text-foreground">
                    2. 选择数据保存方式（严格区分零落盘与持久化）
                  </h3>
                  <div className="grid gap-2 sm:grid-cols-2">
                    {allowTemp && (
                      <button
                        type="button"
                        aria-pressed={destination === 'temp'}
                        onClick={() => {
                          setDestination('temp')
                          setError('')
                        }}
                        className={`flex flex-col gap-1 rounded-md border p-3 text-left transition-colors motion-reduce:transition-none ${
                          destination === 'temp'
                            ? 'border-accent bg-accent-soft/40 text-foreground'
                            : 'border-separator bg-surface text-foreground hover:bg-surface-secondary/50'
                        }`}
                      >
                        <span className="flex items-center gap-1.5 text-xs font-semibold">
                          <FileSpreadsheet size={14} className="text-accent" aria-hidden />
                          临时分析（零落盘 · 仅本次画布内存）
                        </span>
                        <span className="text-[11px] leading-relaxed text-muted">
                          不写入服务器磁盘与存储配额，也不写入持久草稿，刷新页面或切换画布后立即清空。
                        </span>
                      </button>
                    )}
                    {allowPersistent && (
                      <button
                        type="button"
                        aria-pressed={destination === 'persistent'}
                        onClick={() => {
                          setDestination('persistent')
                          setError('')
                        }}
                        className={`flex flex-col gap-1 rounded-md border p-3 text-left transition-colors motion-reduce:transition-none ${
                          destination === 'persistent'
                            ? 'border-accent bg-accent-soft/40 text-foreground'
                            : 'border-separator bg-surface text-foreground hover:bg-surface-secondary/50'
                        }`}
                      >
                        <span className="flex items-center gap-1.5 text-xs font-semibold">
                          <Database size={14} className="text-accent" aria-hidden />
                          保存为持久文件数据集
                        </span>
                        <span className="text-[11px] leading-relaxed text-muted">
                          落盘至租户受控存储并计入配额，支持五级授权策略、追加新批次、定时调度与正式导出。
                        </span>
                      </button>
                    )}
                  </div>

                  {destination === 'persistent' && allowPersistent && (
                    <div className="grid gap-2.5 rounded-md border border-separator bg-surface-secondary/30 p-3 sm:grid-cols-3">
                      <label className="grid gap-1 text-xs">
                        <span className="font-medium text-foreground">数据集名称</span>
                        <Input
                          aria-label="持久数据集名称"
                          maxLength={80}
                          value={tableName}
                          onChange={(e) => {
                            setTableName(e.target.value)
                          }}
                        />
                      </label>
                      <label className="grid gap-1 text-xs">
                        <span className="font-medium text-foreground">首批标签</span>
                        <Input
                          aria-label="首批标签"
                          maxLength={80}
                          value={batchLabel}
                          onChange={(e) => {
                            setBatchLabel(e.target.value)
                          }}
                        />
                      </label>
                      {projects.length > 0 && (
                        <ProSelect
                          label="归属分析项目（可选）"
                          value={projectId}
                          options={[
                            { value: '', label: '不归属项目（全局独立）' },
                            ...projects.map((p) => ({ value: p.id, label: p.name })),
                          ]}
                          onChange={setProjectId}
                        />
                      )}
                    </div>
                  )}
                </div>
              </section>
            )}

            {error && (
              <p
                role="alert"
                className="rounded-md border border-danger/40 bg-danger-soft/30 px-3 py-2 text-xs text-danger"
              >
                {error}
              </p>
            )}
          </Modal.Body>

          <Modal.Footer className="shrink-0">
            <Button variant="ghost" onPress={handleClose}>
              取消
            </Button>
            <Button
              variant="primary"
              isDisabled={!inspected || inspecting || submitting}
              onPress={() => {
                void handleConfirm()
              }}
            >
              {submitting
                ? destination === 'temp'
                  ? '正在绑定临时表…'
                  : '正在保存数据集…'
                : destination === 'temp'
                  ? '绑定为临时分析表（零落盘）'
                  : '保存为持久文件数据集'}
            </Button>
          </Modal.Footer>
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
