import { Button } from '@heroui/react'
import { useMutation } from '@tanstack/react-query'
import { FolderOpen, GitBranch, LayoutDashboard, Plus, Redo2, Save, Undo2 } from 'lucide-react'
import { useState } from 'react'
import { useStore } from 'zustand'
import type { AnalysisResult, CanvasItem, DatasetItem, RunParameters, Position } from '@/api/generated/model'
import {
  confirmAnalysisPython,
  deleteAnalysisCanvas,
  deriveAnalysisSchema,
  executeAnalysisCanvas,
  getAnalysisCanvas,
  getListAnalysisDatasetsQueryKey,
  getListAnalysisNodeTypesQueryKey,
  useListAnalysisNodeTypes,
  grantAnalysisCanvas,
  saveAnalysisCanvas,
  useListAnalysisDatasets,
} from '@/api/generated/react-query/analysis/analysis'
import { hasPermission } from '@/components/common/Can'
import { ProSelect } from '@/components/common/ProSelect'
import { ApiError } from '@/lib/api-client'
import { formatNumber } from '@/lib/format'
import { withTenantQueryKey } from '@/lib/query-client'
import { sessionManager } from '@/lib/session-manager'
import { CanvasGraph, layout } from './CanvasGraph'
import { Dialog } from './Dialogs'
import { Library, RunDialog, SaveDialog, ShareDialog } from './Library'
import { NodeEditor } from './NodeEditor'
import { NodeLibrary } from './NodeLibrary'
import { allowed, catalogue, createNode, specFor, type Spec } from './schema'
import { PythonConfirmation, codeDigest } from './PythonConfirmation'
import { ResultPanel } from './ResultPanel'
import {
  createWorkspace,
  needsConfirmation,
  address,
  fingerprint,
  issueList,
  missingInputs,
  removeBranch,
  structure,
  validateDraft,
  type Results,
  type Step,
} from './model'

type ModalState =
  | { type: 'library' | 'save' | 'remove' | 'confirm' }
  | { type: 'edit'; node: Step; dataset: DatasetItem; point?: Position }
  | { type: 'run'; target?: string }
  | { type: 'delete' | 'share'; item: CanvasItem }
  | { type: 'replace'; item?: CanvasItem; run: boolean }
function indexResults(result: AnalysisResult): Results {
  return Object.fromEntries(result.nodes.map((n) => [address(n.node_id, n.port), n]))
}
export function CanvasPage() {
  const session = useStore(sessionManager.store, (s) => s.session)
  const tenant = session?.tenant?.tenant_id ?? null
  const can = (code: string) => hasPermission(session?.permissions, code)
  const manage = can('analysis:canvas:manage'),
    execute = can('analysis:canvas:execute'),
    author = can('analysis:python:author')
  const query = useListAnalysisDatasets({
    query: {
      queryKey: withTenantQueryKey(getListAnalysisDatasetsQueryKey(), tenant),
      enabled: !!tenant && can('analysis:dataset:read'),
    },
  })
  const datasets = query.data?.status === 200 ? query.data.data.items : []
  const types = useListAnalysisNodeTypes({
    query: {
      queryKey: withTenantQueryKey(getListAnalysisNodeTypesQueryKey(), tenant),
      enabled: !!tenant && can('analysis:canvas:read'),
      select: (response) => catalogue(response.status === 200 ? response.data.items : []),
    },
  })
  const specs = types.data ?? {}
  const source = Object.values(specs).find((spec) => spec.privacy === 'source')
  const [store] = useState(createWorkspace)
  const [fitRequest, requestFit] = useState(0)
  const { current, past, future, saved, schema, results, open, undo, redo, edit, select, issues } = useStore(store)
  const { plan, selected, parameters } = current
  const node = plan.nodes.find((n) => n.id === selected)
  const root = plan.nodes.find((n) => n.type === 'dataset')
  const dataset = datasets.find((d) => d.id === root?.config.dataset_id)
  const dirty = saved
    ? JSON.stringify(plan) !== JSON.stringify(saved.definition) ||
      JSON.stringify(parameters) !== JSON.stringify(saved.parameters ?? [])
    : !!root
  const editable =
    manage && (!saved || saved.can_edit) && (author || !saved?.definition.nodes.some((n) => n.type === 'python'))
  const pending = plan.nodes.filter((n) => needsConfirmation(n, saved))
  const known = dirty
    ? Object.fromEntries(
        Object.entries(schema).filter(([, result]) => {
          if (!saved || !result) return false
          const id = result.node_id
          return plan.nodes.some((n) => n.id === id) && fingerprint(plan, id) === fingerprint(saved.definition, id)
        }),
      )
    : schema
  const outputs = node ? specs[node.type]?.outputs : undefined
  const port = outputs?.find((p) => p.name === current.port)?.name ?? outputs?.[0]?.name
  const key = port ? address(selected, port) : ''
  const ready = plan.nodes.every((n) => specs[n.type])
  const info = dataset && ready ? structure(plan, selected, dataset, known, specs, port) : undefined
  const problems = ready ? [...issues, ...missingInputs(plan, specs)] : issues
  const [modal, show] = useState<ModalState | null>(null)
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
  const busy = action.isPending
  const error =
    action.error instanceof ApiError
      ? action.error.code === 'ANALYSIS_TIMEOUT'
        ? '分析超时，请缩小范围或单独预览节点。'
        : action.error.message
      : action.error?.message
  const close = () => {
    show(null)
    action.reset()
  }
  const common = { close, busy, error }
  const run = async (item: CanvasItem, values: RunParameters, target?: string) => {
    if (item.definition.nodes.some((n) => needsConfirmation(n, item))) throw new Error('请先确认所有 Python 草稿')
    store.setState({ results: {} })
    const response = await executeAnalysisCanvas(item.id, {
      version: item.version,
      node_id: target,
      parameters: values,
    })
    if (response.status !== 200) throw new Error('运行失败')
    store.setState({ results: indexResults(response.data) })
    show(null)
  }
  const load = async (id: string, keep = false, start = false) => {
    const response = await getAnalysisCanvas(id)
    if (response.status !== 200) throw new Error('画布不可用')
    const item = response.data
    open(item, keep)
    if (!keep) requestFit((n) => n + 1)
    show(null)
    if (!execute) return
    if (start && !item.parameters?.length) {
      await run(item, {})
      return
    }
    const shape = await deriveAnalysisSchema(id, { version: item.version })
    if (shape.status !== 200) throw new Error('无法推导列结构')
    store.setState({ schema: indexResults(shape.data) })
    if (start) show({ type: 'run' })
  }
  const replace = (item?: CanvasItem, start = false) => {
    if (item) action.mutate(() => load(item.id, false, start))
    else {
      open()
      close()
    }
  }
  const requestOpen = (item?: CanvasItem, start = false) => {
    if (dirty) show({ type: 'replace', item, run: start })
    else replace(item, start)
  }
  const preview = (target?: string) => {
    if (!saved || dirty) return
    if (parameters.length) show({ type: 'run', target })
    else action.mutate(() => run(saved, {}, target))
  }
  const configure = (step: Step) => {
    if (dataset) show({ type: 'edit', node: step, dataset })
  }
  const add = (spec: Spec, point?: Position) => {
    if (!dataset || !info || !editable || busy || plan.nodes.length >= 64 || !spec.can_add || !allowed(spec, info))
      return
    let i = plan.nodes.length + 1
    while (plan.nodes.some((n) => n.id === `step_${String(i)}`)) i++
    show({ type: 'edit', node: createNode(spec, `step_${String(i)}`, dataset, info), dataset, point })
  }
  const blocked = !execute || dirty || !saved || !!pending.length || busy
  const result = results[key] ?? known[key]
  if (types.isLoading) return <p role="status">正在加载节点库…</p>
  if (!source || types.isError || plan.nodes.some((n) => !specs[n.type]))
    return <p role="alert">节点目录不可用，请刷新后重试。</p>
  return (
    <div className="grid min-w-0 grid-cols-1 gap-3 text-sm">
      <header className="flex flex-wrap items-center gap-2 rounded-lg border border-separator bg-surface p-3 shadow-surface">
        <div className="mr-auto flex min-w-0 items-center gap-2">
          <h1 className="truncate text-base font-semibold" title={saved?.name}>
            {saved?.name ?? '分析画布'}
          </h1>
          <span className="shrink-0 text-xs whitespace-nowrap text-muted">
            {dirty ? '未保存' : saved ? `版本 ${formatNumber(saved.version)}` : '新建'}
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
              <Plus size={15} />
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
            <FolderOpen size={15} />
            画布与配方
          </Button>
          {editable && (
            <>
              <Button
                size="sm"
                variant="ghost"
                isIconOnly
                aria-label="撤销"
                isDisabled={busy || !past.length}
                onPress={undo}
              >
                <Undo2 size={16} />
              </Button>
              <Button
                size="sm"
                variant="ghost"
                isIconOnly
                aria-label="重做"
                isDisabled={busy || !future.length}
                onPress={redo}
              >
                <Redo2 size={16} />
              </Button>
              <Button
                size="sm"
                variant="outline"
                isDisabled={!root || busy}
                onPress={() => {
                  action.mutate(async () => {
                    edit({ ...current, plan: await layout(plan) })
                    requestFit((n) => n + 1)
                  })
                }}
              >
                <LayoutDashboard size={15} />
                自动布局
              </Button>
              <Button
                size="sm"
                variant="outline"
                isDisabled={!root || busy}
                onPress={() => {
                  show({ type: 'save' })
                }}
              >
                <Save size={15} />
                保存画布
              </Button>
            </>
          )}
          {execute && (
            <Button
              size="sm"
              isDisabled={blocked}
              onPress={() => {
                preview()
              }}
            >
              运行画布
            </Button>
          )}
        </div>
      </header>
      {busy && !modal && <p role="status">正在处理…</p>}
      {error && !modal && (
        <p role="alert" className="rounded-md bg-danger-soft p-2 text-danger-soft-foreground">
          {error}
        </p>
      )}
      {pending.length > 0 && (
        <div className="flex flex-wrap items-center gap-2 rounded-md bg-warning-soft p-3 text-warning-soft-foreground">
          <span>Python 代码待确认，画布暂不能运行。</span>
          {pending.map((n) => (
            <Button
              key={n.id}
              size="sm"
              variant="outline"
              onPress={() => {
                select(n.id)
                if (author && saved?.can_edit && !dirty) show({ type: 'confirm' })
                else configure(n)
              }}
            >
              {author && saved?.can_edit && !dirty ? '核对并确认' : '查看代码'} · {n.id}
            </Button>
          ))}
        </div>
      )}
      <div className="grid min-w-0 grid-cols-1 gap-3 @min-[620px]:grid-cols-[212px_minmax(0,1fr)]">
        <aside
          aria-label="节点库"
          className="flex min-w-0 flex-col gap-2 rounded-lg border border-separator bg-surface p-3 shadow-surface"
        >
          <h2 className="font-semibold">数据集</h2>
          {root ? (
            <Button
              size="sm"
              variant="secondary"
              onPress={() => {
                select(root.id)
              }}
            >
              <span className="truncate" title={dataset?.name}>
                {dataset?.name ?? '数据集不可用'}
              </span>
            </Button>
          ) : (
            <ProSelect
              aria-label={source.label}
              searchable
              placeholder="选择数据集"
              disabled={!editable || !source.can_add || busy}
              value=""
              options={datasets.map((d) => ({ label: d.name, value: d.id }))}
              onChange={(id) => {
                const d = datasets.find((v) => v.id === id)
                if (d)
                  show({
                    type: 'edit',
                    node: createNode(source, 'root', d, structure(plan, '', d, {}, specs)),
                    dataset: d,
                  })
              }}
            />
          )}
          {query.isError ? (
            <p role="alert">数据集加载失败</p>
          ) : (
            !datasets.length &&
            !query.isLoading && <p className="text-xs text-muted">暂无可用数据集，请联系管理员授权。</p>
          )}
          <NodeLibrary specs={specs} info={info} add={add} disabled={busy || !editable || plan.nodes.length >= 64} />
        </aside>
        <section
          aria-label="分析计划"
          className="flex min-h-[380px] min-w-0 flex-col overflow-hidden rounded-lg border border-separator bg-surface shadow-surface"
        >
          {node ? (
            <>
              <div className="flex flex-wrap items-center gap-2 border-b border-separator p-2">
                <span className="mr-auto flex min-w-0 items-center gap-1 text-xs text-muted">
                  <GitBranch size={15} className="shrink-0" />
                  {problems.some((i) => i.node_id === node.id && i.code === 'required_input')
                    ? '请在配置节点中选择上游，或拖动端口连线'
                    : `从「${specFor(specs, node.type).label}」添加分支`}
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
                  variant="outline"
                  size="sm"
                  isDisabled={!dataset || busy}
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
              <div className="relative min-h-80 flex-1">
                <div className="absolute inset-0">
                  <CanvasGraph
                    specs={specs}
                    draft={current}
                    fitRequest={fitRequest}
                    saved={saved}
                    results={results}
                    disabled={busy || !editable}
                    edit={edit}
                    select={select}
                    dataset={dataset}
                    schema={known}
                    issues={problems}
                    drop={add}
                    configure={configure}
                  />
                </div>
              </div>
            </>
          ) : (
            <div className="m-auto flex max-w-sm flex-col items-center gap-3 p-4 text-center">
              <GitBranch size={32} className="text-link" />
              <h2 className="text-base font-semibold">从一个数据集开始分析</h2>
              <p className="text-muted">
                {editable
                  ? '选择数据集，然后在节点库添加步骤。选中任意节点，可以从该处继续分叉。'
                  : '打开已获授权的画布或配方，按你的数据权限运行。'}
              </p>
              <Button
                variant="outline"
                onPress={() => {
                  show({ type: 'library' })
                }}
              >
                打开已保存画布
              </Button>
            </div>
          )}
        </section>
      </div>
      <ResultPanel
        key={JSON.stringify([
          saved?.id,
          selected,
          saved?.version,
          port,
          node && 'display' in node.config ? node.config.display : null,
          !!results[key],
        ])}
        node={node}
        label={node && specFor(specs, node.type).label}
        result={result}
        personal={!!info?.personal}
        grouped={!!info?.grouped}
        disabled={blocked}
        run={() => {
          preview(selected)
        }}
      />
      {modal?.type === 'edit' && (
        <NodeEditor
          specs={specs}
          draft={current}
          initial={modal.node}
          point={modal.point}
          issues={problems.filter((i) => i.node_id === modal.node.id)}
          dataset={modal.dataset}
          schema={known}
          results={results}
          close={close}
          pending={needsConfirmation(modal.node, saved)}
          readOnly={!editable || (modal.node.type === 'python' && !author)}
          apply={(next) => {
            edit(next)
            close()
          }}
        />
      )}
      {modal?.type === 'remove' && (
        <Dialog
          {...common}
          title="删除分支"
          action="删除"
          danger
          submit={() => {
            edit(removeBranch(current))
            close()
          }}
        >
          删除此节点和只依赖此分支的下游步骤？可通过撤销恢复。
        </Dialog>
      )}
      {modal?.type === 'replace' && (
        <Dialog
          {...common}
          title="放弃未保存的修改？"
          danger
          action="放弃修改"
          submit={() => {
            replace(modal.item, modal.run)
          }}
        >
          切换画布将清空本次编辑历史。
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
          parameters={parameters}
          submit={(name, is_recipe) => {
            action.mutate(async () => {
              const issue = validateDraft(current, specs)
              if (issue) throw new Error(issue)
              const response = await saveAnalysisCanvas({
                id: saved?.id,
                version: saved?.version,
                name,
                is_recipe,
                parameters,
                definition: plan,
              })
              if (response.status !== 200) throw new Error('保存失败')
              await load(response.data.id, true)
            })
          }}
        />
      )}
      {modal?.type === 'run' && saved && (
        <RunDialog
          {...common}
          parameters={parameters}
          submit={(values) => {
            action.mutate(() => run(saved, values, modal.target))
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
                if (!dirty) await load(item.id, true)
                else if (saved.version === item.version)
                  store.setState({ saved: { ...saved, version: changed.data.version, grants }, results: {} })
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
              if (saved?.id === modal.item.id) open()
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
          submit={() => {
            action.mutate(async () => {
              await confirmAnalysisPython(saved.id, node.id, {
                version: saved.version,
                code_sha256: await codeDigest(node.config.code),
              })
              await load(saved.id, true)
            })
          }}
        />
      )}
    </div>
  )
}
