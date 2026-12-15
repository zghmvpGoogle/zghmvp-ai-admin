import { Button, Chip, Input, Modal } from '@heroui/react'
import { useMutation } from '@tanstack/react-query'
import { FileSpreadsheet, Layers, Trash2, Upload } from 'lucide-react'
import { useState } from 'react'
import { FileTrigger } from 'react-aria-components'

import type {
  AnalysisProjectItem,
  DatasetItem,
  FileColumnSelection,
  FileDatasetCreateFileFormat,
} from '@/api/generated/model'
import {
  appendAnalysisDatasetBatch,
  createAnalysisFileDataset,
  deleteAnalysisDatasetBatch,
  getListAnalysisDatasetBatchesQueryKey,
  inspectAnalysisExcel,
  useListAnalysisDatasetBatches,
} from '@/api/generated/react-query/analysis/analysis'
import { ProSelect } from '@/components/common/ProSelect'
import { ApiError } from '@/lib/api-client'
import { formatDateTime, formatNumber } from '@/lib/format'
import { withTenantQueryKey } from '@/lib/query-client'

const ACCEPTED_FILE_TYPES = ['.xlsx', '.csv', '.tsv']

interface ColumnDraft {
  index: number
  header: string
  included: boolean
  name: string
  label: string
  kind: 'dimension' | 'measure'
}

interface ParsedUpload {
  filename: string
  fileFormat: FileDatasetCreateFileFormat
  base64: string
  sheet: string
  sheets: string[]
  columns: ColumnDraft[]
  totalRows: number
}

function fileToBase64(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader()
    reader.onload = () => {
      const result = typeof reader.result === 'string' ? reader.result : ''
      const comma = result.indexOf(',')
      resolve(comma >= 0 ? result.slice(comma + 1) : result)
    }
    reader.onerror = () => {
      reject(new Error('无法读取本地文件'))
    }
    reader.readAsDataURL(file)
  })
}

function detectFormat(filename: string): FileDatasetCreateFileFormat {
  const lower = filename.toLowerCase()
  if (lower.endsWith('.tsv')) return 'tsv'
  if (lower.endsWith('.csv')) return 'csv'
  if (lower.endsWith('.xlsx')) return 'xlsx'
  return 'auto'
}

function formatConflictMessage(error: unknown): { message: string; isDuplicateContent: boolean } {
  if (!(error instanceof ApiError)) {
    return { message: error instanceof Error ? error.message : '操作失败，请稍后重试', isDuplicateContent: false }
  }
  const detail = error.detail as Record<string, unknown> | null | undefined
  const conflictKind = typeof detail?.conflict_kind === 'string' ? detail.conflict_kind : ''
  if (conflictKind === 'schema_mismatch') {
    const parts: string[] = []
    const missing = Array.isArray(detail?.missing_columns) ? detail.missing_columns.map(String) : []
    const extra = Array.isArray(detail?.extra_columns) ? detail.extra_columns.map(String) : []
    const types = Array.isArray(detail?.type_mismatches) ? detail.type_mismatches.map(String) : []
    if (missing.length > 0) parts.push(`缺少列：${missing.join('、')}`)
    if (extra.length > 0) parts.push(`多出列：${extra.join('、')}`)
    if (types.length > 0) parts.push(`角色不一致：${types.join('、')}`)
    return {
      message: `${error.message}${parts.length > 0 ? `（${parts.join('；')}）` : ''}`,
      isDuplicateContent: false,
    }
  }
  return {
    message: error.message,
    isDuplicateContent: conflictKind === 'duplicate_batch_content',
  }
}

async function inspectLocalTable(
  file: File,
  expectedColumns?: Record<string, 'dimension' | 'measure'>,
): Promise<ParsedUpload> {
  if (file.size > 2 * 1024 * 1024) {
    throw new Error('单个文件不能超过 2 MiB')
  }
  const base64 = await fileToBase64(file)
  const fileFormat = detectFormat(file.name)
  const parserFmt = fileFormat === 'tsv' ? 'csv' : fileFormat
  const runId = crypto.randomUUID()
  const first = await inspectAnalysisExcel(
    {
      run_id: runId,
      node_id: 'file_persist',
      xlsx: base64,
      file_format: parserFmt,
    },
    { cache: 'no-store' },
  )
  if (first.status !== 200 || !first.data.sheets.length) {
    throw new Error('无法读取工作表列表，请检查文件格式')
  }
  const sheet = first.data.sheets[0]
  if (!sheet) {
    throw new Error('文件中没有可见工作表')
  }
  const second = await inspectAnalysisExcel(
    {
      run_id: runId,
      node_id: 'file_persist',
      xlsx: base64,
      sheet,
      file_format: parserFmt,
    },
    { cache: 'no-store' },
  )
  if (second.status !== 200) {
    throw new Error('无法解析表格列结构')
  }
  const suggested = second.data.suggested_columns ?? []
  const columns: ColumnDraft[] = suggested.map((col) => {
    const expectedRole = expectedColumns?.[col.name]
    return {
      index: col.index,
      header: col.header,
      included: expectedColumns ? Boolean(expectedRole) : true,
      name: col.name,
      label: col.header || col.name,
      kind: expectedRole ?? col.kind,
    }
  })
  return {
    filename: file.name,
    fileFormat,
    base64,
    sheet,
    sheets: first.data.sheets,
    columns,
    totalRows: second.data.total_rows ?? 0,
  }
}

const STANDALONE_PROJECT = '__standalone__'

export function CreateFileDatasetModal({
  projects = [],
  close,
  done,
}: {
  projects?: readonly AnalysisProjectItem[]
  close: () => void
  done: () => void
}) {
  const [name, setName] = useState('')
  const [batchLabel, setBatchLabel] = useState('批次 1')
  const [projectId, setProjectId] = useState<string>(STANDALONE_PROJECT)
  const [parsed, setParsed] = useState<ParsedUpload | null>(null)
  const [inspecting, setInspecting] = useState(false)
  const [inspectError, setInspectError] = useState('')

  const projectOptions = [
    { value: STANDALONE_PROJECT, label: '独立分析（不归属项目）' },
    ...projects.filter((p) => p.status === 'active' && p.can_edit).map((p) => ({ value: p.id, label: p.name })),
  ]

  const mutation = useMutation({
    mutationFn: async () => {
      if (!parsed) throw new Error('请先选择要保存的表格文件')
      const selected: FileColumnSelection[] = parsed.columns
        .filter((c) => c.included)
        .map((c) => ({
          index: c.index,
          name: c.name.trim(),
          kind: c.kind,
          label: c.label.trim() || c.name.trim(),
        }))
      if (selected.length === 0) throw new Error('请至少保留一列')
      await createAnalysisFileDataset({
        name: name.trim(),
        project_id: projectId === STANDALONE_PROJECT ? null : projectId,
        original_filename: parsed.filename,
        batch_label: batchLabel.trim() || '批次 1',
        xlsx: parsed.base64,
        sheet: parsed.sheet,
        file_format: parsed.fileFormat,
        selected_columns: selected,
      })
    },
    onSuccess: done,
  })

  async function handleSelectFile(files: FileList | null) {
    const file = files?.[0]
    if (!file) return
    setInspecting(true)
    setInspectError('')
    try {
      const next = await inspectLocalTable(file)
      setParsed(next)
      if (!name.trim()) {
        setName(file.name.replace(/\.(xlsx|csv|tsv)$/i, '').slice(0, 80))
      }
    } catch (err) {
      setInspectError(err instanceof Error ? err.message : '表格解析失败')
      setParsed(null)
    } finally {
      setInspecting(false)
    }
  }

  return (
    <Modal.Backdrop
      isOpen
      onOpenChange={(open) => {
        if (!open && !mutation.isPending) close()
      }}
    >
      <Modal.Container placement="center" className="p-4 sm:p-6">
        <Modal.Dialog className="flex max-h-[min(85dvh,840px)] w-full max-w-[640px] flex-col overflow-hidden rounded-lg">
          <Modal.Header className="shrink-0">
            <Modal.Heading>保存为持久文件数据集</Modal.Heading>
          </Modal.Header>
          <Modal.Body className="flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto overscroll-contain text-sm">
            <p className="rounded-md border border-separator bg-surface-secondary/50 px-3 py-2 text-xs text-muted">
              显式保存的文件将经隔离解析后落盘至当前租户存储空间，计入存储配额并支持版本标记与批次追加；默认仅创建者可见，需另行配置五级策略后共享。画布内的临时本地表格仍保持零落盘，不会自动进入此列表。
            </p>

            <div className="flex flex-wrap items-center gap-2">
              <FileTrigger acceptedFileTypes={ACCEPTED_FILE_TYPES} onSelect={(files) => void handleSelectFile(files)}>
                <Button size="sm" variant="outline" isDisabled={inspecting || mutation.isPending}>
                  <Upload size={14} aria-hidden />
                  {parsed ? '重新选择文件' : '选择 .xlsx / .csv / .tsv'}
                </Button>
              </FileTrigger>
              {parsed && (
                <span className="text-xs text-muted tabular-nums">
                  {parsed.filename} · 工作表 {parsed.sheet} · 约 {formatNumber(parsed.totalRows)} 行
                </span>
              )}
            </div>

            {inspecting && (
              <p role="status" className="text-xs text-muted">
                正在隔离解析表格结构…
              </p>
            )}
            {inspectError && (
              <p role="alert" className="text-xs text-danger">
                {inspectError}
              </p>
            )}

            <div className="grid gap-3 sm:grid-cols-2">
              <label className="grid gap-1 text-xs">
                <span className="font-medium text-foreground">数据集名称</span>
                <Input
                  maxLength={80}
                  placeholder="例如：华东门店价格采集"
                  value={name}
                  onChange={(e) => {
                    setName(e.target.value)
                  }}
                />
              </label>
              <label className="grid gap-1 text-xs">
                <span className="font-medium text-foreground">首批标签</span>
                <Input
                  maxLength={80}
                  placeholder="例如：2026-04-A批"
                  value={batchLabel}
                  onChange={(e) => {
                    setBatchLabel(e.target.value)
                  }}
                />
              </label>
            </div>

            {projectOptions.length > 1 && (
              <ProSelect
                label="所属项目"
                description="可选。归属项目后遵循项目成员与归档权限约束。"
                value={projectId}
                options={projectOptions}
                onChange={setProjectId}
              />
            )}

            {parsed && (
              <div className="flex flex-col gap-2">
                <h3 className="text-xs font-medium text-foreground">字段结构与分析角色</h3>
                <ul className="grid gap-2" aria-label="解析字段列表">
                  {parsed.columns.map((col, idx) => (
                    <li
                      key={col.index}
                      className="grid grid-cols-1 items-center gap-2 rounded-md border border-separator px-2.5 py-2 sm:grid-cols-[minmax(0,1fr)_minmax(0,1fr)_120px_auto]"
                    >
                      <Input
                        aria-label={`字段标识 ${col.header}`}
                        value={col.name}
                        onChange={(e) => {
                          setParsed((prev) =>
                            prev
                              ? {
                                  ...prev,
                                  columns: prev.columns.map((c, i) => (i === idx ? { ...c, name: e.target.value } : c)),
                                }
                              : prev,
                          )
                        }}
                      />
                      <Input
                        aria-label={`显示名称 ${col.header}`}
                        value={col.label}
                        onChange={(e) => {
                          setParsed((prev) =>
                            prev
                              ? {
                                  ...prev,
                                  columns: prev.columns.map((c, i) =>
                                    i === idx ? { ...c, label: e.target.value } : c,
                                  ),
                                }
                              : prev,
                          )
                        }}
                      />
                      <ProSelect
                        aria-label={`字段角色 ${col.header}`}
                        value={col.kind}
                        options={[
                          { value: 'dimension', label: '维度' },
                          { value: 'measure', label: '度量' },
                        ]}
                        onChange={(v) => {
                          setParsed((prev) =>
                            prev
                              ? {
                                  ...prev,
                                  columns: prev.columns.map((c, i) =>
                                    i === idx ? { ...c, kind: v === 'measure' ? 'measure' : 'dimension' } : c,
                                  ),
                                }
                              : prev,
                          )
                        }}
                      />
                      <Button
                        size="sm"
                        variant={col.included ? 'secondary' : 'ghost'}
                        aria-pressed={col.included}
                        onPress={() => {
                          setParsed((prev) =>
                            prev
                              ? {
                                  ...prev,
                                  columns: prev.columns.map((c, i) =>
                                    i === idx ? { ...c, included: !c.included } : c,
                                  ),
                                }
                              : prev,
                          )
                        }}
                      >
                        {col.included ? '保留' : '已忽略'}
                      </Button>
                    </li>
                  ))}
                </ul>
              </div>
            )}

            {mutation.isError && (
              <p role="alert" className="text-xs text-danger">
                {formatConflictMessage(mutation.error).message}
              </p>
            )}
          </Modal.Body>
          <Modal.Footer className="shrink-0">
            <Button variant="ghost" isDisabled={mutation.isPending} onPress={close}>
              取消
            </Button>
            <Button
              variant="primary"
              isDisabled={!parsed || !name.trim() || inspecting || mutation.isPending}
              onPress={() => {
                mutation.mutate()
              }}
            >
              <FileSpreadsheet size={14} aria-hidden />
              保存到持久文件数据集
            </Button>
          </Modal.Footer>
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}

export function FileBatchesModal({
  tenant,
  dataset,
  canManage,
  close,
  onChanged,
}: {
  tenant: string
  dataset: DatasetItem
  canManage: boolean
  close: () => void
  onChanged: () => void
}) {
  const batchesQuery = useListAnalysisDatasetBatches(dataset.id, undefined, {
    query: {
      queryKey: withTenantQueryKey(getListAnalysisDatasetBatchesQueryKey(dataset.id), tenant),
    },
  })
  const [batchLabel, setBatchLabel] = useState('')
  const [parsed, setParsed] = useState<ParsedUpload | null>(null)
  const [inspecting, setInspecting] = useState(false)
  const [inspectError, setInspectError] = useState('')
  const [allowDuplicate, setAllowDuplicate] = useState(false)

  const data = batchesQuery.data?.status === 200 ? batchesQuery.data.data : null
  const activeCount = (data?.items ?? []).filter((b) => b.status === 'active').length

  const appendMutation = useMutation({
    mutationFn: async (forceDuplicate: boolean) => {
      if (!parsed || !data) throw new Error('请先选择待追加的批次文件')
      const selected: FileColumnSelection[] = parsed.columns
        .filter((c) => c.included)
        .map((c) => ({ index: c.index, name: c.name.trim(), kind: c.kind }))
      await appendAnalysisDatasetBatch(dataset.id, {
        expected_version: data.dataset_version,
        original_filename: parsed.filename,
        batch_label: batchLabel.trim() || `批次 ${String((data.items.length || 0) + 1)}`,
        xlsx: parsed.base64,
        sheet: parsed.sheet,
        file_format: parsed.fileFormat,
        selected_columns: selected,
        allow_duplicate_content: forceDuplicate,
      })
    },
    onSuccess: () => {
      setParsed(null)
      setBatchLabel('')
      setAllowDuplicate(false)
      void batchesQuery.refetch()
      onChanged()
    },
  })

  const deleteMutation = useMutation({
    mutationFn: async (batchId: string) => {
      if (!data) return
      await deleteAnalysisDatasetBatch(dataset.id, batchId, { version: data.dataset_version })
    },
    onSuccess: () => {
      void batchesQuery.refetch()
      onChanged()
    },
  })

  async function handleSelectAppendFile(files: FileList | null) {
    const file = files?.[0]
    if (!file) return
    setInspecting(true)
    setInspectError('')
    setAllowDuplicate(false)
    appendMutation.reset()
    try {
      const next = await inspectLocalTable(file, dataset.columns)
      setParsed(next)
      if (!batchLabel.trim()) {
        setBatchLabel(`批次 ${String((data?.items.length ?? 0) + 1)}`)
      }
    } catch (err) {
      setInspectError(err instanceof Error ? err.message : '批次文件解析失败')
      setParsed(null)
    } finally {
      setInspecting(false)
    }
  }

  const conflictInfo = appendMutation.isError ? formatConflictMessage(appendMutation.error) : null

  return (
    <Modal.Backdrop
      isOpen
      onOpenChange={(open) => {
        if (!open && !appendMutation.isPending && !deleteMutation.isPending) close()
      }}
    >
      <Modal.Container placement="center" className="p-4 sm:p-6">
        <Modal.Dialog className="flex max-h-[min(85dvh,840px)] w-full max-w-[680px] flex-col overflow-hidden rounded-lg">
          <Modal.Header className="shrink-0">
            <Modal.Heading>{dataset.name} · 批次与输入版本</Modal.Heading>
          </Modal.Header>
          <Modal.Body className="flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto overscroll-contain text-sm">
            {data && (
              <div className="flex flex-wrap items-center gap-2 rounded-md border border-separator bg-surface-secondary/50 px-3 py-2 text-xs tabular-nums">
                <Chip size="sm" variant="soft" color="accent">
                  <Layers size={12} className="me-1 inline" aria-hidden />
                  输入版本 v{formatNumber(data.input_version)}
                </Chip>
                <span className="text-muted">数据集版本 {formatNumber(data.dataset_version)}</span>
                <span className="text-muted">活跃累计 {formatNumber(data.total_rows)} 行</span>
              </div>
            )}

            {batchesQuery.isLoading ? (
              <p role="status" className="py-4 text-center text-xs text-muted">
                正在加载批次记录…
              </p>
            ) : batchesQuery.isError ? (
              <p role="alert" className="text-xs text-danger">
                无法加载文件批次列表，请稍后重试。
              </p>
            ) : (
              <ul className="grid gap-2" aria-label="文件批次列表">
                {(data?.items ?? []).map((batch) => (
                  <li
                    key={batch.id}
                    className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-separator px-3 py-2"
                  >
                    <div className="flex min-w-0 flex-col gap-0.5">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span className="font-medium text-foreground">
                          第 {formatNumber(batch.batch_no)} 批 · {batch.batch_label}
                        </span>
                        <Chip size="sm" variant="soft" color={batch.status === 'active' ? 'success' : 'default'}>
                          {batch.status === 'active' ? '生效中' : '已移除'}
                        </Chip>
                        <Chip size="sm" variant="soft">
                          v{formatNumber(batch.input_version)}
                        </Chip>
                      </div>
                      <span className="text-xs text-muted tabular-nums">
                        {batch.original_filename} · {batch.file_format.toUpperCase()} · {formatNumber(batch.row_count)}{' '}
                        行 · {formatDateTime(batch.created_at)}
                      </span>
                    </div>
                    {canManage && batch.status === 'active' && (
                      <Button
                        size="sm"
                        variant="ghost"
                        className="text-danger"
                        aria-label={`移除第 ${String(batch.batch_no)} 批 ${batch.batch_label}`}
                        isDisabled={activeCount <= 1 || deleteMutation.isPending}
                        onPress={() => {
                          deleteMutation.mutate(batch.id)
                        }}
                      >
                        <Trash2 size={13} aria-hidden />
                        移除批次
                      </Button>
                    )}
                  </li>
                ))}
              </ul>
            )}

            {canManage && activeCount === 1 && (
              <p className="text-xs text-muted">
                每个持久文件数据集至少需保留 1 个有效批次，追加新批次后可移除旧批次。
              </p>
            )}

            {deleteMutation.isError && (
              <p role="alert" className="text-xs text-danger">
                {formatConflictMessage(deleteMutation.error).message}
              </p>
            )}

            {canManage && data && (
              <section className="flex flex-col gap-3 rounded-md border border-separator p-3">
                <h3 className="text-xs font-semibold text-foreground">追加新批次（列顺序颠倒将自动按列名对齐）</h3>
                <div className="flex flex-wrap items-center gap-2">
                  <FileTrigger
                    acceptedFileTypes={ACCEPTED_FILE_TYPES}
                    onSelect={(files) => void handleSelectAppendFile(files)}
                  >
                    <Button size="sm" variant="outline" isDisabled={inspecting || appendMutation.isPending}>
                      <Upload size={14} aria-hidden />
                      {parsed ? '更换批次文件' : '选择批次文件'}
                    </Button>
                  </FileTrigger>
                  {parsed && (
                    <span className="text-xs text-muted tabular-nums">
                      {parsed.filename} · 约 {formatNumber(parsed.totalRows)} 行
                    </span>
                  )}
                </div>

                {inspecting && (
                  <p role="status" className="text-xs text-muted">
                    正在校验批次列结构…
                  </p>
                )}
                {inspectError && (
                  <p role="alert" className="text-xs text-danger">
                    {inspectError}
                  </p>
                )}

                {parsed && (
                  <div className="flex flex-wrap items-end gap-2">
                    <label className="grid min-w-[180px] flex-1 gap-1 text-xs">
                      <span className="font-medium text-foreground">批次标签</span>
                      <Input
                        maxLength={80}
                        value={batchLabel}
                        onChange={(e) => {
                          setBatchLabel(e.target.value)
                        }}
                      />
                    </label>
                    <Button
                      size="sm"
                      variant="primary"
                      isDisabled={appendMutation.isPending || !batchLabel.trim()}
                      onPress={() => {
                        appendMutation.mutate(allowDuplicate)
                      }}
                    >
                      确认追加批次
                    </Button>
                  </div>
                )}

                {conflictInfo && (
                  <div
                    role="alert"
                    className="flex flex-col gap-2 rounded-md border border-warning/40 bg-warning-soft/40 p-2.5 text-xs text-warning-soft-foreground"
                  >
                    <p>{conflictInfo.message}</p>
                    {conflictInfo.isDuplicateContent && (
                      <Button
                        size="sm"
                        variant="outline"
                        isDisabled={appendMutation.isPending}
                        onPress={() => {
                          setAllowDuplicate(true)
                          appendMutation.mutate(true)
                        }}
                      >
                        我已核实非误操作，仍以此内容追加
                      </Button>
                    )}
                  </div>
                )}
              </section>
            )}
          </Modal.Body>
          <Modal.Footer className="shrink-0">
            <Button variant="ghost" isDisabled={appendMutation.isPending || deleteMutation.isPending} onPress={close}>
              关闭
            </Button>
          </Modal.Footer>
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
