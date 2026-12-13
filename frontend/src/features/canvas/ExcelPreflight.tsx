import { Button } from '@heroui/react'
import { useEffect, useRef, useState } from 'react'
import { FileTrigger } from 'react-aria-components'
import type { DatasetItem, ExcelPreview, InspectAnalysisExcelBody, Plan } from '@/api/generated/model'
import { inspectAnalysisExcel } from '@/api/generated/react-query/analysis/analysis'
import { ProNumberInput } from '@/components/common/ProNumberInput'
import { ProSelect } from '@/components/common/ProSelect'
import { ApiError } from '@/lib/api-client'
import { formatNumber } from '@/lib/format'
import { sessionStore } from '@/stores/session-store'
import { Dialog } from './Dialogs'
import { ancestors } from './model'

interface Prepared {
  run_id?: string
  excel_inputs?: Record<string, string>
}
interface Prompt {
  run: string
  node: string
  dataset: DatasetItem
  index: number
  total: number
  finish: (ticket: string | null) => void
}

// 文件、预览和凭据都不进入工作副本、查询缓存或对话。多入口按本次祖先闭包逐个确认。
export function useExcelPreflight() {
  const [prompt, show] = useState<Prompt>()
  const pending = useRef<Prompt | null>(null)
  useEffect(() => {
    const unsubscribe = sessionStore.subscribe((state, before) => {
      if (state.sessionVersion !== before.sessionVersion) pending.current?.finish(null)
    })
    return () => {
      unsubscribe()
      pending.current?.finish(null)
    }
  }, [])
  async function prepare(plan: Plan, target: string | undefined, datasets: DatasetItem[]): Promise<Prepared | null> {
    const nodes = (target ? ancestors(plan, target) : plan.nodes).filter((n) => n.type === 'excel')
    if (!nodes.length) return {}
    if (pending.current) throw new Error('请先完成或取消当前文件选择')
    const session = sessionStore.getState().sessionVersion
    const run = crypto.randomUUID()
    const inputs: Record<string, string> = {}
    for (const [index, node] of nodes.entries()) {
      const dataset = datasets.find((d) => d.id === node.config.dataset_id && !d.person_related)
      if (!dataset) throw new Error('请重新选择已获授权的非涉人数据集模板')
      const ticket = await new Promise<string | null>((resolve) => {
        const next: Prompt = {
          run,
          node: node.id,
          dataset,
          index,
          total: nodes.length,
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
      if (!ticket || sessionStore.getState().sessionVersion !== session) return null
      inputs[node.id] = ticket
    }
    return { run_id: run, excel_inputs: inputs }
  }
  return { prepare, dialog: prompt && <WorkbookDialog key={`${prompt.run}:${prompt.node}`} {...prompt} /> }
}

function encode(file: File, signal: AbortSignal) {
  return new Promise<string>((resolve, reject) => {
    const reader = new FileReader()
    reader.onload = () => {
      const data = typeof reader.result === 'string' && reader.result.split(',')[1]
      if (data) resolve(data)
      else reject(new Error('文件为空'))
    }
    reader.onabort = reader.onerror = () => {
      reject(new Error('无法读取文件'))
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

function WorkbookDialog({ run, node, dataset, index, total, finish }: Prompt) {
  const [file, setFile] = useState<File>()
  const [sheets, setSheets] = useState<string[]>([])
  const [sheet, setSheet] = useState('')
  const [header, setHeader] = useState<number | null>(1)
  const [columns, setColumns] = useState<string[]>([])
  const [department, setDepartment] = useState<number>()
  const [mode, setMode] = useState<InspectAnalysisExcelBody['department_mode']>()
  const [mapping, setMapping] = useState<Record<string, number>>({})
  const [preview, setPreview] = useState<ExcelPreview>()
  const [error, fail] = useState('')
  const [busy, setBusy] = useState(false)
  const controller = useRef<AbortController | null>(null)
  useEffect(() => () => controller.current?.abort(), [])
  useEffect(() => {
    if (!preview) return
    const timer = window.setTimeout(() => {
      setPreview(undefined)
      fail('本次预览已过期，请重新核对。')
    }, 240000)
    return () => {
      window.clearTimeout(timer)
    }
  }, [preview])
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
        if (!first) throw new Error('没有可见的工作表')
        setSheets(data.sheets)
        setSheet(first)
      } else if (!params.mapping) {
        setColumns(data.columns)
        setDepartment(data.department ?? undefined)
        setMapping(data.suggested)
      } else if (data.ticket) setPreview(data)
      else throw new Error('缺少本次运行凭据')
    } catch (cause) {
      if (!signal.aborted) fail(cause instanceof ApiError ? cause.message : '无法核对工作簿，请重新选择文件。')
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
  const submit = () => {
    if (busy || !file || !header || !sheet) return
    if (preview?.ticket) finish(preview.ticket)
    else
      void inspect(file, { sheet, header, ...(columns.length ? { mapping, department, department_mode: mode } : {}) })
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
        preview ? (index + 1 === total ? '确认并运行' : '确认并选择下一份') : columns.length ? '核对并预览' : '读取表头'
      }
      disabled={busy || !sheet || !header || (!!columns.length && (!ready || !!duplicate))}
      submit={submit}
      error={error}
    >
      <div className="grid gap-1 text-muted">
        <p>
          节点 {node} · 第 {formatNumber(index + 1)} 份，共 {formatNumber(total)} 份
        </p>
        <p>仅限非涉人数据，文件仅用于本次运行。请选择不超过 2 MiB 的 .xlsx 文件，不含宏、公式或外部链接。</p>
        <p>请为每行填写部门编号、唯一名称或完整路径，整列使用同一种格式。</p>
      </div>
      <div className="flex min-w-0 items-center gap-3">
        <FileTrigger acceptedFileTypes={['.xlsx']} onSelect={pick}>
          <Button variant="outline" isDisabled={busy}>
            {file ? '重新选择' : '选择 Excel 文件'}
          </Button>
        </FileTrigger>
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
            已核对 {formatNumber(preview.count)} 行，预览前 {formatNumber(preview.rows?.length)} 行。请在 4 分钟内确认。
          </p>
          <div className="overflow-auto rounded-md border border-separator">
            <table className="w-full text-start text-sm tabular-nums" aria-label="授权数据预览">
              <thead className="bg-surface-secondary">
                <tr>
                  {fields.map((field) => (
                    <th scope="col" key={field} className="p-2 text-start whitespace-nowrap">
                      {field} · {preview.types?.[field]}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {preview.rows?.map((row, i) => (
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
