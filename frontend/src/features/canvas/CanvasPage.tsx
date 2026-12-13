import { Button } from '@heroui/react'
import { useMutation } from '@tanstack/react-query'
import {
  FolderOpen,
  GitBranch,
  LayoutDashboard,
  PanelLeftClose,
  PanelLeftOpen,
  Play,
  Plus,
  Redo2,
  Save,
  Undo2,
} from 'lucide-react'
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { useStore } from 'zustand'
import type { CanvasItem, DatasetItem, RunParameters, Position } from '@/api/generated/model'
import {
  confirmAnalysisPython,
  deleteAnalysisCanvas,
  getListAnalysisDatasetsQueryKey,
  getListAnalysisNodeTypesQueryKey,
  useListAnalysisNodeTypes,
  grantAnalysisCanvas,
  saveAnalysisCanvas,
  useListAnalysisDatasets,
} from '@/api/generated/react-query/analysis/analysis'
import { GetAnalysisRun200Response } from '@/api/generated/zod/analysis/analysis.zod'
import { hasPermission } from '@/components/common/Can'
import { ProSelect } from '@/components/common/ProSelect'
import { useAnalysisBinding } from '@/features/ai/analysis-context'
import { ApiError } from '@/lib/api-client'
import { formatNumber } from '@/lib/format'
import { withTenantQueryKey } from '@/lib/query-client'
import { sessionManager } from '@/lib/session-manager'
import { CanvasGraph, layout } from './CanvasGraph'
import { difference } from './proposal'
import { describeSelection } from './assistant'
import { useCanvasRun } from './run'
import { useExcelPreflight } from './ExcelPreflight'
import { Dialog } from './Dialogs'
import { contentOf, useDraftSession } from './drafts'
import { Library, RunDialog, SaveDialog, ShareDialog } from './Library'
import { NodeEditor } from './NodeEditor'
import { NodeLibrary } from './NodeLibrary'
import { allowed, catalogue, specFor, type Spec } from './schema'
import { PythonConfirmation, codeDigest } from './PythonConfirmation'
import { ResultDock, Workbench } from './ResultDock'
import {
  createWorkspace,
  runPorts,
  needsConfirmation,
  savedPythonPending,
  address,
  fingerprint,
  issueList,
  issueMessage,
  ancestors,
  isSource,
  draftIssues,
  describeIssue,
  placeNode,
  unconfigured,
  removeBranch,
  structure,
  validateDraft,
  type Step,
} from './model'

type ModalState =
  | { type: 'library' | 'save' | 'remove' | 'confirm' | 'discard' }
  | { type: 'edit'; node: Step }
  | { type: 'run'; target?: string; port?: string }
  | { type: 'delete' | 'share'; item: CanvasItem }
  | { type: 'replace'; item?: CanvasItem; run: boolean }
interface CanvasPageProps {
  initialCanvasId?: string
  onCanvasChange: (id?: string) => void
  sourceActions?: ReactNode
}

export function CanvasPage({ initialCanvasId, onCanvasChange, sourceActions }: CanvasPageProps) {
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
  const specs = useMemo(() => types.data ?? {}, [types.data])
  const source = specs.dataset
  const [store] = useState(createWorkspace)
  const [fitRequest, requestFit] = useState(0)
  const [collapsed, collapse] = useState(false)
  const [revealRequest, requestReveal] = useState<{ id: string }>()
  const narrow = useRef<boolean | undefined>(undefined)
  const observeWidth = useCallback((container: HTMLDivElement | null) => {
    if (!container) return
    const observer = new ResizeObserver(([entry]) => {
      if (!entry?.contentRect.width) return
      const next = entry.contentRect.width < 640
      if (next !== narrow.current) {
        narrow.current = next
        requestReveal(undefined)
        collapse(next)
      }
    })
    observer.observe(container)
    return () => {
      observer.disconnect()
    }
  }, [])
  const {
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
    draftReady,
    draftUnavailable,
    conflict,
    validationError,
  } = useStore(store)
  const { plan, selected, parameters } = current
  const execution = useCanvasRun(plan)
  const excel = useExcelPreflight()
  const pendingRun = useRef<{ canvasId?: string; values: RunParameters } | null>(null)
  useLayoutEffect(() => {
    // 路由可能先于工作区切换。配方从列表直接运行时，路由同步到本次画布仍然有效。
    if (pendingRun.current?.canvasId !== initialCanvasId) pendingRun.current = null
  }, [initialCanvasId])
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
  const node = plan.nodes.find((n) => n.id === selected)
  const roots = plan.nodes.filter(isSource)
  const connectedRoot = ancestors(plan, selected).find(isSource)
  const root = connectedRoot ?? roots[0]
  const dataset = datasets.find((d) => d.id === root?.config.dataset_id)
  const hasPerson = roots.some((n) => datasets.some((d) => d.id === n.config.dataset_id && d.person_related))
  const dirty = saved
    ? JSON.stringify(plan) !== JSON.stringify(saved.definition) ||
      JSON.stringify(parameters) !== JSON.stringify(saved.parameters ?? [])
    : plan.nodes.length > 0
  const editable =
    manage &&
    draftReady &&
    !draftUnavailable &&
    !conflict &&
    (!saved || saved.can_edit) &&
    (author || !saved?.definition.nodes.some((n) => n.type === 'python'))
  const catalogueVersions = useMemo(
    () =>
      query.data?.status === 200 ? Object.fromEntries(query.data.data.items.map((d) => [d.id, d.version])) : undefined,
    [query.data],
  )
  const versions = roots.every((n) => !n.config.dataset_id || catalogueVersions?.[n.config.dataset_id] !== undefined)
    ? catalogueVersions
    : undefined
  const drafts = useDraftSession(
    store,
    can('analysis:canvas:read'),
    editable,
    versions,
    dirty,
    execute,
    onCanvasChange,
    initialCanvasId,
  )
  const pending = plan.nodes.filter((n) => needsConfirmation(n, saved))
  const changedCode =
    dirty &&
    plan.nodes.some(
      (n) =>
        (n.type === 'sql' || n.type === 'python') &&
        (!saved?.definition.nodes.some((old) => old.id === n.id) ||
          fingerprint(plan, n.id) !== fingerprint(saved.definition, n.id)),
    )
  const outputs = node ? specs[node.type]?.outputs : undefined
  const port = outputs?.find((p) => p.name === current.port)?.name ?? outputs?.[0]?.name
  const key = port ? address(selected, port) : ''
  const diff = comparison && difference(plan, comparison.draft.plan)
  const ready = plan.nodes.every((n) => specs[n.type])
  const info = connectedRoot && dataset && ready ? structure(plan, selected, datasets, known, specs, port) : undefined
  const problems = useMemo(() => (ready ? draftIssues(plan, specs, issues) : issues), [ready, issues, plan, specs])
  const selectedProblem = problems.find((i) => i.node_id === selected)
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
  const busy = action.isPending || (manage && !draftReady && !draftError)
  useAnalysisBinding(
    tenant,
    saved?.id,
    execute &&
      versions &&
      !dirty &&
      !conflict &&
      !inputEdge &&
      !comparison &&
      lastRun?.state === 'succeeded' &&
      !lastRun.candidate &&
      key
      ? results[key]?.evidence
      : null,
    editable && ready && versions
      ? { store, specs, dataset, datasets, flush: () => drafts.flush(), blocked: busy || !!modal || !!draftError }
      : undefined,
    !inputEdge && !comparison && !conflict && versions && ready
      ? describeSelection({
          current,
          specs,
          port,
          problem: selectedProblem,
          candidate: dirty || !!lastRun?.candidate,
          running: execution.running || lastRun?.state === 'running',
          progress: execute ? progress : [],
          started: lastRun?.started,
          result: execute && lastRun?.state === 'succeeded' && !stale.has(selected) ? results[key] : undefined,
          personal: info?.personal,
          grouped: info?.grouped,
        })
      : undefined,
  )
  const error =
    action.error instanceof ApiError
      ? action.error.code === 'ANALYSIS_TIMEOUT'
        ? '分析超时，请缩小范围或单独预览节点。'
        : issues[0]
          ? issueMessage(issues[0])
          : action.error.message
      : action.error?.message
  const close = () => {
    show(null)
    action.reset()
  }
  const common = { close, busy, error }
  const run = async (values: RunParameters, target?: string, output?: string) => {
    const snapshot = store.getState()
    const item = snapshot.saved
    if (savedPythonPending(item) || snapshot.current.plan.nodes.some((n) => needsConfirmation(n, item)))
      throw new Error('请先确认所有 Python 草稿')
    if (dirty && target && !versions) throw new Error('草稿依赖的数据集不可用，请重新打开')
    const candidate = dirty && target && output && versions
    if (!candidate && !item) throw new Error('请先选择要预览的端口')
    const ports = runPorts(snapshot.current.plan, { specs, datasets, schema: snapshot.schema }, target, output)
    show(null)
    // 运行值仅属于本次提交。预检期间换画布或重新提交后，旧文件不能用于执行。
    const submission = { canvasId: item?.id, values }
    const signature = JSON.stringify([snapshot.current.plan, snapshot.current.parameters, values])
    pendingRun.current = submission
    let prepared
    try {
      prepared = await excel.prepare(snapshot.current.plan, target, datasets)
      if (!prepared) return
      const latest = store.getState()
      const pending = pendingRun.current
      if (
        pending !== submission ||
        snapshot.revision !== latest.revision ||
        snapshot.saved !== latest.saved ||
        signature !== JSON.stringify([latest.current.plan, latest.current.parameters, pending.values])
      )
        throw new Error('画布或参数已更改，请重新发起运行。')
    } finally {
      if (pendingRun.current === submission) pendingRun.current = null
    }
    let id: string | undefined
    try {
      const result = await execution.start(
        snapshot.current.plan,
        target,
        (run_id, stream) => {
          id = run_id
          snapshot.beginRun(run_id, ports, !!candidate)
          if (candidate && target && output)
            return stream.preview({
              ...contentOf(snapshot.current, candidate, item),
              excel_inputs: prepared.excel_inputs,
              run_id,
              node_id: target,
              port: output,
              values,
            })
          if (!item) throw new Error('请先保存画布')
          return stream.execute(item.id, {
            excel_inputs: prepared.excel_inputs,
            run_id,
            version: item.version,
            node_id: target,
            port: output,
            parameters: values,
          })
        },
        snapshot.mergePort,
        prepared.run_id,
      )
      if (!id) return
      if (!result) {
        snapshot.stopRun(id, 'cancelled')
        return
      }
      if (result.status?.run_id !== id) throw new Error('运行编号不一致')
      snapshot.finishRun(result.status, result.nodes)
    } catch (error) {
      const status = GetAnalysisRun200Response.safeParse(error instanceof ApiError && error.detail?.status)
      if (id) snapshot.stopRun(id, 'failed', status.success && status.data.run_id === id ? status.data.nodes : [])
      if (error instanceof ApiError) throw error
      throw new Error('运行失败，请检查配置后重试。', { cause: error })
    }
  }
  const load = async (id: string, keep = false, start = false) => {
    const item = await drafts.load(id, keep, !start && !keep)
    if (initialCanvasId !== id) onCanvasChange(id)
    if (!keep) requestFit((n) => n + 1)
    show(null)
    if (execute && start) {
      if (item.parameters?.length) show({ type: 'run' })
      else await run({})
    }
  }
  const replace = (item?: CanvasItem, start = false) => {
    action.mutate(async () => {
      if (draftReady) await drafts.flush()
      if (item) return load(item.id, false, start)
      await drafts.open()
      onCanvasChange()
      show(null)
    })
  }
  const requestOpen = (item?: CanvasItem, start = false) => {
    if (dirty) show({ type: 'replace', item, run: start })
    else replace(item, start)
  }
  const preview = (target?: string, output?: string, keepSelection = false) => {
    if (target && !keepSelection) select(target, output)
    if (parameters.length) show({ type: 'run', target, port: output })
    else action.mutate(() => run({}, target, output))
  }
  const configure = (step: Step) => {
    if (!busy) show({ type: 'edit', node: step })
  }
  const add = (spec: Spec, point?: Position, item?: DatasetItem) => {
    if (!editable || busy || plan.nodes.length >= 64 || !spec.can_add) return
    const attach = !point && info && allowed(spec, info)
    edit(placeNode({ ...current, port: attach ? port : undefined }, spec, point, item))
    if (!point) requestFit((n) => n + 1)
  }
  const hint = !execute
    ? '仅可查看结构，预览需要运行权限。'
    : conflict
      ? '请先处理版本冲突。'
      : savedPythonPending(saved)
        ? '正式版本还有未确认的 Python 代码，请先确认代码或正式保存修改。'
        : ready && problems[0]
          ? describeIssue(plan, specs, problems[0])
          : changedCode
            ? '请先正式保存代码和上游配置，确认 Python 后再预览。'
            : undefined
  const blocked = !!hint || !versions || !dataset || !!pending.length || busy || !!validationError || !!draftError
  const visibleResults = execute && versions && !conflict ? results : {}
  if (types.isLoading) return <p role="status">正在加载节点库…</p>
  if (!source || types.isError || plan.nodes.some((n) => !specs[n.type]))
    return <p role="alert">节点目录不可用，请刷新后重试。</p>
  return (
    <div ref={observeWidth} className="flex h-[calc(100dvh-84px)] min-h-[620px] min-w-0 flex-col gap-2 text-sm">
      <header className="flex flex-wrap items-center gap-2 bg-surface pb-1">
        <div className="me-auto flex min-w-0 items-center gap-2">
          <Button
            size="sm"
            variant="outline"
            aria-controls="canvas-library"
            aria-expanded={!collapsed}
            aria-label={collapsed ? '展开节点库' : '收起节点库'}
            onPress={() => {
              requestReveal(collapsed && narrow.current ? { id: (comparison?.draft ?? current).selected } : undefined)
              collapse(!collapsed)
            }}
          >
            {collapsed ? <PanelLeftOpen size={15} /> : <PanelLeftClose size={15} />}节点库
          </Button>
          <h1 className="truncate text-base font-semibold" title={saved?.name}>
            {saved?.name ?? '分析画布'}
          </h1>
          <span className="shrink-0 text-xs whitespace-nowrap text-muted">
            {dirty
              ? draftError
                ? '未同步'
                : draftStatus || '未保存'
              : saved
                ? `版本 ${formatNumber(saved.version)}`
                : '新建'}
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
                isDisabled={
                  !!comparison ||
                  !root ||
                  busy ||
                  conflict ||
                  !!draftError ||
                  (dirty && !sqlPending && plan.nodes.some((n) => n.type === 'sql'))
                }
                onPress={() => {
                  show({ type: 'save' })
                }}
              >
                <Save size={15} />
                保存画布
              </Button>
            </>
          )}
          {execution.running ? (
            <Button
              size="sm"
              variant="outline"
              onPress={() => {
                action.reset()
                if (lastRun) store.getState().stopRun(lastRun.id, 'cancelled')
                void execution.cancel()
              }}
            >
              取消运行
            </Button>
          ) : (
            execute && (
              <Button
                size="sm"
                isDisabled={!!comparison || blocked || dirty || !saved}
                onPress={() => {
                  preview()
                }}
              >
                <Play size={14} />
                运行画布
              </Button>
            )
          )}
        </div>
      </header>
      {busy && !modal && (
        <p role="status" className="sr-only">
          {execution.running ? '正在运行分析…' : '正在处理…'}
        </p>
      )}
      {execution.warning && <p role="alert">{execution.warning}</p>}
      {(conflict || draftError || validationError) && (
        <div
          role="alert"
          className="flex flex-wrap items-center gap-2 rounded-md bg-warning-soft p-3 text-warning-soft-foreground"
        >
          {conflict ? '正式画布或数据集已更新。已保留原草稿，不能覆盖新版本。' : draftError || validationError}
          {draftError && (
            <Button
              size="sm"
              variant="outline"
              onPress={() => {
                store.setState({ draftError: '' })
              }}
            >
              重试同步
            </Button>
          )}
          <Button
            size="sm"
            variant="outline"
            onPress={() => {
              if (!draftReady) {
                store.setState({ draftError: '' })
                return
              }
              action.mutate(async () => {
                if (saved) await load(saved.id)
                else await drafts.open()
              })
            }}
          >
            重新打开
          </Button>
        </div>
      )}
      {(dirty || conflict || draftUnavailable) && draftReady && (
        <div className="flex flex-wrap items-center gap-2 text-xs text-muted">
          {draftUnavailable ? (
            <span role="alert" className="text-sm text-foreground">
              个人草稿依赖的数据集或权限已不可用。
              {saved ? '当前显示正式版本。丢弃草稿不会修改正式版本。' : '丢弃草稿后可重新创建画布。'}
            </span>
          ) : (
            <span role="status">仅本人可见。正式保存后协作者才能查看更新。</span>
          )}
          <Button
            size="sm"
            variant="ghost"
            isDisabled={busy}
            onPress={() => {
              show({ type: 'discard' })
            }}
          >
            {draftUnavailable && !saved ? '丢弃草稿并重新开始' : '丢弃个人草稿'}
          </Button>
        </div>
      )}
      {error && !modal && (
        <p role="alert" className="rounded-md bg-danger-soft p-2 text-danger-soft-foreground">
          {error}
          {failed && (
            <Button
              size="sm"
              variant="ghost"
              onPress={() => {
                select(failed.node_id)
              }}
            >
              查看失败节点 · {failed.node_id}
            </Button>
          )}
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
      <Workbench
        dock={
          <ResultDock
            draft={comparison ? { ...current, selected: '' } : current}
            specs={specs}
            datasets={datasets}
            schema={versions ? known : {}}
            results={visibleResults}
            inputEdge={inputEdge}
            inspectInput={inspectInput}
            select={select}
            preview={(target, output) => {
              preview(target, output, !!inputEdge)
            }}
            progress={progress}
            stale={stale}
            running={execution.running}
            failure={lastRun?.state === 'failed' || lastRun?.state === 'cancelled' ? lastRun.state : undefined}
            disabled={blocked}
            candidate={lastRun?.candidate}
            hint={hint}
          />
        }
      >
        <div className="flex min-h-0 min-w-0 flex-1 flex-col @min-[640px]:flex-row">
          <aside
            id="canvas-library"
            aria-label="节点库"
            className={`${collapsed ? 'hidden' : 'flex'} max-h-36 min-h-0 min-w-0 shrink-0 flex-col gap-2 overflow-y-auto overscroll-contain border-b border-separator bg-surface p-3 @min-[640px]:max-h-none @min-[640px]:w-[208px] @min-[640px]:border-e @min-[640px]:border-b-0`}
          >
            <h2 className="text-xs font-semibold text-muted">数据集</h2>
            {editable && source.can_add && sourceActions}
            {editable && source.can_add && (
              <div
                draggable={!busy && plan.nodes.length < 64}
                onDragStart={(event) => {
                  event.dataTransfer.setData('application/x-canvas-node', source.type)
                }}
              >
                <Button
                  className="w-full cursor-grab"
                  variant="ghost"
                  size="sm"
                  isDisabled={busy || plan.nodes.length >= 64}
                  onPress={() => {
                    add(source)
                  }}
                >
                  <Plus size={15} />
                  添加空白数据源
                </Button>
              </div>
            )}
            {roots.map((entry) => {
              const item = datasets.find((d) => d.id === entry.config.dataset_id)
              return (
                <Button
                  key={entry.id}
                  size="sm"
                  variant={entry.id === selected ? 'secondary' : 'ghost'}
                  aria-pressed={entry.id === selected}
                  onPress={() => {
                    select(entry.id)
                  }}
                >
                  <span className="truncate" title={item?.name}>
                    {entry.type === 'excel' && 'Excel · '}
                    {item?.name ?? (unconfigured(entry) ? '待选择数据集' : '数据集不可用')}
                  </span>
                </Button>
              )
            })}
            {(editable || !root) && (
              <ProSelect
                aria-label={source.label}
                searchable
                placeholder={root ? '添加数据集' : '选择数据集'}
                disabled={!editable || !source.can_add || busy || plan.nodes.length >= 64}
                value=""
                options={datasets
                  .filter((d) => !d.person_related || !hasPerson)
                  .map((d) => ({ label: d.name, value: d.id }))}
                onChange={(id) => {
                  const d = datasets.find((v) => v.id === id)
                  if (d) add(source, undefined, d)
                }}
              />
            )}
            {query.isError ? (
              <p role="alert">数据集加载失败</p>
            ) : (
              !datasets.length &&
              !query.isLoading && <p className="text-xs text-muted">暂无可用数据集，请联系管理员授权。</p>
            )}
            <NodeLibrary specs={specs} add={add} disabled={busy || !editable || plan.nodes.length >= 64} />
          </aside>
          <section aria-label="分析计划" className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden bg-surface">
            {branch && !comparison && (
              <div className="flex flex-wrap items-center justify-between gap-2 border-b border-separator p-2 text-xs">
                <span>已保留提案分支（仅本次编辑）</span>
                <Button
                  size="sm"
                  variant="outline"
                  onPress={() => {
                    store.setState({ comparison: branch })
                  }}
                >
                  对比分支
                </Button>
                <Button
                  size="sm"
                  variant="ghost"
                  onPress={() => {
                    store.setState({ branch: undefined })
                  }}
                >
                  移除分支
                </Button>
              </div>
            )}
            {comparison && diff ? (
              <>
                <div className="flex flex-wrap items-center justify-between gap-2 border-b border-separator p-2 text-xs">
                  <strong>{comparison === branch ? '分支对比' : '提案差异'}</strong>
                  <span>仅预览，当前草稿未改变</span>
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
            ) : node ? (
              <>
                <div className="flex flex-wrap items-center gap-2 border-b border-separator p-2">
                  <span className="mr-auto flex min-w-0 items-center gap-1 text-xs text-muted">
                    <GitBranch size={15} className="shrink-0" />
                    {selectedProblem
                      ? describeIssue(plan, specs, selectedProblem)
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
                    isDisabled={busy}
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
                <div className="relative min-h-0 flex-1">
                  <div className="absolute inset-0">
                    <CanvasGraph
                      specs={specs}
                      draft={current}
                      fitRequest={fitRequest}
                      revealRequest={revealRequest}
                      saved={saved}
                      sqlPending={sqlPending}
                      results={visibleResults}
                      stale={stale}
                      progress={progress}
                      disabled={busy || !editable}
                      edit={edit}
                      select={select}
                      datasets={datasets}
                      schema={known}
                      preview={blocked ? undefined : preview}
                      issues={problems}
                      drop={add}
                      configure={configure}
                    />
                  </div>
                </div>
              </>
            ) : (
              <div
                className="flex flex-1 flex-col items-center justify-center gap-3 p-4 text-center"
                onDragOver={(event) => {
                  if (editable && event.dataTransfer.types.includes('application/x-canvas-node')) event.preventDefault()
                }}
                onDrop={(event) => {
                  event.preventDefault()
                  const spec = specs[event.dataTransfer.getData('application/x-canvas-node')]
                  if (!spec) return
                  const bounds = event.currentTarget.getBoundingClientRect()
                  add(spec, { x: event.clientX - bounds.left, y: event.clientY - bounds.top })
                }}
              >
                <GitBranch size={32} className="text-link" />
                <h2 className="text-base font-semibold">从一个数据集开始分析</h2>
                <p className="text-muted">
                  {editable
                    ? '选择数据集或拖入空白数据源。拖入节点后，先连线，再双击配置。'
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
      </Workbench>
      {modal?.type === 'edit' && (
        <NodeEditor
          specs={specs}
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
          close={close}
          pending={needsConfirmation(modal.node, saved)}
          readOnly={!editable || (modal.node.type === 'python' && !author)}
          apply={(next, proposal) => {
            edit(next, proposal)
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
      {modal?.type === 'discard' && (
        <Dialog
          {...common}
          title="丢弃个人草稿？"
          action="丢弃草稿"
          danger
          submit={() => {
            action.mutate(async () => {
              await drafts.discard()
              show(null)
            })
          }}
        >
          未正式保存的修改将被删除，无法撤销。
        </Dialog>
      )}
      {modal?.type === 'replace' && (
        <Dialog
          {...common}
          title="切换画布？"
          action="继续切换"
          submit={() => {
            replace(modal.item, modal.run)
          }}
        >
          个人草稿会保留，切换后将清空本次撤销历史。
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
          sql={plan.nodes.filter((n) => n.type === 'sql').filter((n) => sqlPending?.includes(n.id))}
          submit={(name, is_recipe, confirmed) => {
            action.mutate(async () => {
              const issue = validateDraft(current, specs)
              if (issue) throw new Error(issue)
              const draft_revision = await drafts.flush()
              const response = await saveAnalysisCanvas({
                sql_confirmations: Object.fromEntries(
                  await Promise.all(confirmed.map(async (n) => [n.id, await codeDigest(n.config.sql)] as const)),
                ),
                proposal_id: proposalId,
                draft_revision,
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
                else if (saved.version === item.version) {
                  store.getState().clearRun()
                  store.setState({ saved: { ...saved, version: changed.data.version, grants } })
                }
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
              if (saved?.id === modal.item.id) {
                await drafts.open()
                onCanvasChange()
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
