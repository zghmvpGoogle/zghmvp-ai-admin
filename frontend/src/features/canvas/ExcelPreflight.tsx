import { Button, Chip } from '@heroui/react'
import { Check, Clock } from 'lucide-react'
import { useCallback, useEffect, useRef, useState } from 'react'
import { FileTrigger } from 'react-aria-components'
import type { DatasetItem, ExcelPreview, InspectAnalysisExcelBody, Plan } from '@/api/generated/model'
import { inspectAnalysisExcel } from '@/api/generated/react-query/analysis/analysis'
import { ProNumberInput } from '@/components/common/ProNumberInput'
import { ProSelect } from '@/components/common/ProSelect'
import { ApiError } from '@/lib/api-client'
import { formatNumber } from '@/lib/format'
import { sessionStore } from '@/stores/session-store'
import { Dialog } from './Dialogs'
import { nodeDisplayName, safeAncestors } from './model'
import { formatDataType, type Catalogue } from './schema'

export interface CachedExcelBinding {
  readonly nodeId: string
  readonly datasetId: string
  readonly datasetVersion: number
  readonly file: File
  readonly sheet: string
  readonly header: number
  readonly columns: string[]
  readonly department: number
  readonly departmentMode: NonNullable<InspectAnalysisExcelBody['department_mode']>
  readonly mapping: Record<string, number>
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
  dataset: DatasetItem
  index: number
  total: number
  deadline?: number
  initialBinding?: CachedExcelBinding
  initialError?: string
  reusableBinding?: CachedExcelBinding
  finish: (result: TicketResult | null) => void
}

class PreflightError extends Error {}

const TICKET_TTL_MS = 240_000

function savedIdOf(saved: unknown): string | undefined {
  if (saved && typeof saved === 'object' && 'id' in saved && typeof saved.id === 'string') {
    return saved.id
  }
  return undefined
}

// 文件、预览和凭据都不进入工作副本、查询缓存或对话。多入口按本次祖先闭包逐个确认。
// 设计期本页内存仅暂存同画布、同模板版本的 File 与映射配置，切换画布/会话/刷新立即清空。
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

  async function inspectCachedSilently(
    run: string,
    dataset: DatasetItem,
    cached: CachedExcelBinding,
  ): Promise<TicketResult> {
    const controller = new AbortController()
    const xlsx = await encode(cached.file, controller.signal)
    const response = await inspectAnalysisExcel(
      {
        run_id: run,
        node_id: cached.nodeId,
        dataset_id: dataset.id,
        version: dataset.version,
        xlsx,
        sheet: cached.sheet,
        header: cached.header,
        department: cached.department,
        department_mode: cached.departmentMode,
        mapping: cached.mapping,
      },
      { signal: controller.signal, cache: 'no-store' },
    )
    if (response.status !== 200 || !response.data.ticket) {
      throw new PreflightError('缓存的 Excel 文件核对未通过，请重新确认。')
    }
    return {
      ticket: response.data.ticket,
      issuedAt: Date.now(),
      binding: cached,
    }
  }

  async function configureNode(plan: Plan, nodeId: string, dataset: DatasetItem, specs?: Catalogue): Promise<boolean> {
    if (pending.current) throw new Error('请先完成或取消当前文件选择')
    const existing = cacheRef.current[nodeId]
    const reusableBinding =
      existing && existing.datasetId === dataset.id && existing.datasetVersion === dataset.version
        ? existing
        : undefined
    const run = crypto.randomUUID()
    const result = await new Promise<TicketResult | null>((resolve) => {
      const next: Prompt = {
        mode: 'configure',
        run,
        node: nodeId,
        nodeLabel: nodeDisplayName(plan, nodeId, specs),
        dataset,
        index: 0,
        total: 1,
        reusableBinding,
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
    if (!result) return false
    setNodeCache(nodeId, result.binding)
    return true
  }

  async function prepare(
    plan: Plan,
    target: string | undefined,
    datasets: DatasetItem[],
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
      const dataset = datasets.find((d) => d.id === node.config.dataset_id && !d.person_related)
      if (!dataset) throw new Error('请重新选择已获授权的非涉人数据集模板')
      if (deadline !== undefined && Date.now() >= deadline) {
        throw new PreflightError('首个 Excel 凭据已过期，请重新发起运行。')
      }
      const existing = cacheRef.current[node.id]
      const validCached =
        existing && existing.datasetId === dataset.id && existing.datasetVersion === dataset.version
          ? existing
          : undefined
      if (existing && !validCached) clearNode(node.id)

      let result: TicketResult | null = null
      let fallbackError: string | undefined
      if (reuseCached && validCached) {
        try {
          result = await inspectCachedSilently(run, dataset, validCached)
        } catch (cause) {
          fallbackError =
            cause instanceof ApiError || cause instanceof PreflightError
              ? cause.message
              : '无法核对缓存的 Excel 文件，请重新确认或更换文件。'
        }
      }

      if (!result) {
        result = await new Promise<TicketResult | null>((resolve) => {
          const next: Prompt = {
            mode: 'run',
            run,
            node: node.id,
            nodeLabel: nodeDisplayName(plan, node.id, specs),
            dataset,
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
      else if (Date.now() >= deadline) throw new PreflightError('首个 Excel 凭据已过期，请重新发起运行。')
      setNodeCache(node.id, result.binding)
      inputs[node.id] = result.ticket
    }
    return { run_id: run, excel_inputs: inputs }
  }
  return {
    prepare,
    configureNode,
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
  dataset,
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
  const [columns, setColumns] = useState<string[]>(initialBinding?.columns ?? [])
  const [department, setDepartment] = useState<number | undefined>(initialBinding?.department)
  const [mode, setMode] = useState<InspectAnalysisExcelBody['department_mode']>(initialBinding?.departmentMode)
  const [mapping, setMapping] = useState<Record<string, number>>(initialBinding?.mapping ?? {})
  const [preview, setPreview] = useState<{ data: ExcelPreview; issuedAt: number }>()
  const [deadlineExpired, setDeadlineExpired] = useState(false)
  const [nowTs, setNowTs] = useState(() => Date.now())
  const [error, fail] = useState(initialError ?? '')
  const [busy, setBusy] = useState(false)
  const controller = useRef<AbortController | null>(null)
  useEffect(() => () => controller.current?.abort(), [])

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

  const currentStep = preview ? 4 : columns.length ? (department !== undefined && mode ? 3 : 2) : file ? 2 : 1
  const steps = ['选择文件', '表头与部门', '字段映射', '核对预览'] as const
  useEffect(() => {
    if (deadline === undefined) return
    const remaining = Math.max(0, deadline - Date.now())
    const timer = window.setTimeout(() => {
      setDeadlineExpired(true)
      setPreview(undefined)
      fail('首个 Excel 凭据已过期，请取消后重新发起运行。')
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
  const fields = Object.keys(dataset.columns)
  const ready = department && mode && fields.every((field) => mapping[field])
  const duplicate = ready && new Set([department, ...Object.values(mapping)]).size !== fields.length + 1
  const options = columns.map((label, i) => ({ value: String(i + 1), label: `${label} 列` }))
  const reset = () => {
    fail('')
    setPreview(undefined)
    setColumns([])
    setMapping({})
    setDepartment(undefined)
    setMode(undefined)
  }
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
          dataset_id: dataset.id,
          version: dataset.version,
          xlsx,
          ...params,
        },
        { signal, cache: 'no-store' },
      )
      if (signal.aborted) return
      if (response.status !== 200) throw new Error('无法核对工作簿')
      const data = response.data
      if (!params.sheet) {
        const first = data.sheets[0]
        if (!first) throw new PreflightError('没有可见的工作表')
        setSheets(data.sheets)
        setSheet(first)
      } else if (!params.mapping) {
        if (!data.columns.length) {
          throw new PreflightError('当前表头行未读取到有效列，请调整表头行号后重试。')
        }
        setColumns(data.columns)
        setDepartment(data.department ?? undefined)
        setMapping(data.suggested)
      } else if (data.ticket) setPreview({ data, issuedAt: Date.now() })
      else throw new PreflightError('缺少本次运行凭据')
    } catch (cause) {
      if (!signal.aborted)
        fail(
          cause instanceof ApiError || cause instanceof PreflightError
            ? cause.message
            : '无法核对工作簿，请重新选择文件。',
        )
    } finally {
      if (!signal.aborted) setBusy(false)
    }
  }
  function pick(files: FileList | null) {
    const selected = files?.[0]
    if (!selected) return
    reset()
    setSheets([])
    setSheet('')
    setHeader(1)
    setFile(undefined)
    if (!/\.xlsx$/i.test(selected.name) || selected.size === 0 || selected.size > 2 * 1024 ** 2) {
      fail('请选择非空且不超过 2 MiB 的 .xlsx 文件。')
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
    setColumns(reusableBinding.columns)
    setDepartment(reusableBinding.department)
    setMode(reusableBinding.departmentMode)
    setMapping(reusableBinding.mapping)
    void inspect(reusableBinding.file, {
      sheet: reusableBinding.sheet,
      header: reusableBinding.header,
      department: reusableBinding.department,
      department_mode: reusableBinding.departmentMode,
      mapping: reusableBinding.mapping,
    })
  }
  const submit = () => {
    if (busy || deadlineExpired || !file || !header || !sheet) return
    if (preview?.data.ticket && department !== undefined && mode) {
      finish({
        ticket: preview.data.ticket,
        issuedAt: preview.issuedAt,
        binding: {
          nodeId: node,
          datasetId: dataset.id,
          datasetVersion: dataset.version,
          file,
          sheet,
          header,
          columns,
          department,
          departmentMode: mode,
          mapping,
        },
      })
    } else {
      void inspect(file, { sheet, header, ...(columns.length ? { mapping, department, department_mode: mode } : {}) })
    }
  }
  return (
    <Dialog
      large
      title={`Excel 输入 · ${dataset.name}`}
      close={() => {
        controller.current?.abort()
        finish(null)
      }}
      action={
        preview
          ? dialogMode === 'configure'
            ? '确认并挂载'
            : index + 1 === total
              ? '确认并运行'
              : '确认并选择下一份'
          : columns.length
            ? '核对并预览'
            : '读取表头'
      }
      disabled={busy || deadlineExpired || !sheet || !header || (!!columns.length && (!ready || !!duplicate))}
      submit={submit}
      error={error}
    >
      <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-separator bg-surface-secondary/50 px-3 py-2">
        <ol aria-label="Excel 预检进度" className="flex flex-wrap items-center gap-2 text-xs">
          {steps.map((stepLabel, stepIdx) => {
            const stepNo = stepIdx + 1
            const done = stepNo < currentStep || (stepNo === 4 && Boolean(preview))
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
      <div className="grid gap-1 text-muted">
        <p>
          节点 {nodeLabel} · 第 {formatNumber(index + 1)} 份，共 {formatNumber(total)} 份
        </p>
        <p>仅限非涉人数据，文件仅用于本次运行。请选择不超过 2 MiB 的 .xlsx 文件，不含宏、公式或外部链接。</p>
        <p>请为每行填写部门编号、唯一名称或完整路径，整列使用同一种格式。</p>
      </div>
      <div className="flex min-w-0 flex-wrap items-center gap-2">
        <FileTrigger acceptedFileTypes={['.xlsx']} onSelect={pick}>
          <Button variant="outline" isDisabled={busy}>
            {file ? '重新选择' : '选择 Excel 文件'}
          </Button>
        </FileTrigger>
        {!file && reusableBinding && (
          <Button size="sm" variant="secondary" isDisabled={busy} onPress={applyReusable}>
            沿用测试文件（{reusableBinding.file.name}）
          </Button>
        )}
        <span className="truncate">{file?.name}</span>
      </div>
      {!!sheets.length && (
        <div className="grid min-w-0 gap-3 sm:grid-cols-2">
          <ProSelect
            label="工作表"
            value={sheet}
            options={sheets.map((label) => ({ label, value: label }))}
            disabled={busy}
            onChange={(value) => {
              reset()
              setSheet(value)
            }}
          />
          <ProNumberInput
            label="表头行号"
            value={header}
            min={1}
            max={100}
            disabled={busy}
            onChange={(value) => {
              reset()
              setHeader(value)
            }}
          />
        </div>
      )}
      {!!columns.length && (
        <>
          <p className="text-muted">
            按 Excel 列字母选择。只精确匹配你有权限的部门，名称须在授权范围内唯一。未映射列不参与运行。
          </p>
          <div className="grid min-w-0 gap-3 sm:grid-cols-2">
            <ProSelect
              label="部门列"
              value={String(department ?? '')}
              options={options}
              disabled={busy}
              onChange={(value) => {
                fail('')
                setPreview(undefined)
                setDepartment(Number(value))
              }}
            />
            <ProSelect
              label="部门匹配方式"
              value={mode ?? ''}
              options={[
                { value: 'uuid', label: '部门编号（UUID）' },
                { value: 'name', label: '唯一部门名称' },
                { value: 'path', label: '完整部门路径' },
              ]}
              disabled={busy}
              onChange={(value) => {
                if (value !== 'uuid' && value !== 'name' && value !== 'path') return
                fail('')
                setPreview(undefined)
                setMode(value)
              }}
            />
            {fields.map((field) => (
              <ProSelect
                key={field}
                label={`${field} · ${dataset.columns[field] === 'measure' ? '度量' : '维度'}`}
                value={String(mapping[field] ?? '')}
                options={options}
                disabled={busy}
                onChange={(value) => {
                  fail('')
                  setPreview(undefined)
                  setMapping({ ...mapping, [field]: Number(value) })
                }}
              />
            ))}
          </div>
          {mode === 'path' && (
            <p className="text-muted">
              从根部门开始，用 / 分隔各级，如「总部/华东区/销售部」。各级都须有权限，名称含 / 时请改用部门编号。
            </p>
          )}
          {duplicate && (
            <p role="alert" className="text-danger">
              部门和各字段需要使用不同的列。
            </p>
          )}
        </>
      )}
      {busy && <p role="status">正在核对工作簿…</p>}
      {preview && (
        <>
          <p role="status">
            已核对 {formatNumber(preview.data.count)} 行，预览前 {formatNumber(preview.data.rows?.length)} 行。请在 4
            分钟内确认。
          </p>
          <div className="overflow-auto rounded-md border border-separator">
            <table className="w-full text-start text-sm tabular-nums" aria-label="授权数据预览">
              <thead className="bg-surface-secondary">
                <tr>
                  {fields.map((field) => (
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
                    {fields.map((field) => {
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
