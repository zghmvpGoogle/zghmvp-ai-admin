import { Button, Chip, Tabs } from '@heroui/react'
import {
  ChevronDown,
  ChevronUp,
  Crosshair,
  Database,
  Download,
  Eye,
  GitCompareArrows,
  Maximize2,
  Minimize2,
  PanelBottom,
  Zap,
} from 'lucide-react'
import {
  createContext,
  useContext,
  useEffect,
  useId,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type CSSProperties,
  type ReactNode,
} from 'react'
import type { ChartConfig, DatasetItem, NodeStatus } from '@/api/generated/model'
import { extractAdditiveAggregateColumns, type ChartBranchSelection } from '@/components/charts/chart-interactions'
import { formatNumber } from '@/lib/format'
import {
  address,
  incoming,
  isValidChartConfig,
  modes,
  nodeDisplayName,
  rowSummary,
  safeAncestors,
  structure,
  unconfigured,
  type Display,
  type Draft,
  type PortResult,
  type Results,
  type Step,
} from './model'
import {
  SUPPORTED_NODE_DIFF_TYPES,
  type InspectNodeDiffFn,
  type NodeDiffPanelContext,
  type PreparedExcelDiffInputs,
} from './NodeDiffPanel'
import {
  defaultDisplayForNode,
  resolveDisplayControls,
  RESULT_VIEWS,
  RESULT_VIEWS_WITH_DIFF,
  ResultPanel,
  RunProgressList,
  type ResultView,
} from './ResultPanel'
import { specFor, type Catalogue } from './schema'

const minimum = 25
const maximum = 70
function clamp(value: number) {
  return Math.max(minimum, Math.min(maximum, Math.round(value)))
}

interface WorkbenchControlState {
  collapsed: boolean
  maximized: boolean
  toggleCollapsed: () => void
  toggleMaximized: () => void
  setHosted: (hosted: boolean) => void
}

const WorkbenchContext = createContext<WorkbenchControlState | null>(null)

// 最大化只覆盖工作区（含画布与右侧栏），保留画布实例、相机、面板高度与键盘焦点。
export function Workbench({
  children,
  dock,
  side,
  defaultCollapsed = false,
  autoExpandSignal = 0,
  toggleSignal = 0,
  collapsedSummary,
}: {
  children: ReactNode
  dock: ReactNode
  side?: ReactNode
  defaultCollapsed?: boolean
  autoExpandSignal?: number
  toggleSignal?: number
  collapsedSummary?: string
}) {
  const [size, resize] = useState(40)
  const [maximized, maximize] = useState(false)
  const [collapsed, setCollapsed] = useState(defaultCollapsed)
  const [hosted, setHosted] = useState(false)
  const lastAutoExpand = useRef(autoExpandSignal)
  const lastToggle = useRef(toggleSignal)
  const id = useId()

  useEffect(() => {
    if (autoExpandSignal > lastAutoExpand.current) {
      lastAutoExpand.current = autoExpandSignal
      setCollapsed(false)
    }
  }, [autoExpandSignal])

  useEffect(() => {
    if (toggleSignal > lastToggle.current) {
      lastToggle.current = toggleSignal
      setCollapsed((prev) => {
        if (!prev && maximized) maximize(false)
        return !prev
      })
    }
  }, [toggleSignal, maximized])

  const controls: WorkbenchControlState = {
    collapsed,
    maximized,
    toggleCollapsed: () => {
      setCollapsed((prev) => {
        if (!prev && maximized) maximize(false)
        return !prev
      })
    },
    toggleMaximized: () => {
      maximize((prev) => {
        if (!prev && collapsed) setCollapsed(false)
        return !prev
      })
    },
    setHosted,
  }
  return (
    <WorkbenchContext.Provider value={controls}>
      <div
        data-testid="canvas-workbench"
        style={
          {
            '--workbench-dock-row': collapsed ? 'auto' : `minmax(0, ${String(size)}%)`,
          } as CSSProperties
        }
        className="relative flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden bg-surface @min-[640px]:grid @min-[640px]:grid-cols-[minmax(0,1fr)_auto] @min-[640px]:grid-rows-[minmax(0,1fr)_var(--workbench-dock-row)]"
      >
        <div
          data-testid="canvas-workbench-stage"
          inert={maximized}
          className="flex min-h-0 min-w-0 flex-1 @min-[640px]:col-start-1 @min-[640px]:row-start-1"
        >
          {children}
        </div>
        {side && (
          <div
            data-testid="canvas-workbench-side"
            inert={maximized}
            className="flex min-h-0 shrink-0 flex-col @min-[640px]:col-start-2 @min-[640px]:row-span-2 @min-[640px]:row-start-1 @min-[640px]:flex-row"
          >
            {side}
          </div>
        )}
        <section
          id={id}
          aria-label="节点结果"
          style={maximized ? undefined : collapsed ? { flexBasis: 'auto' } : { flexBasis: `${String(size)}%` }}
          className={`flex min-h-0 min-w-0 flex-col border-t border-separator bg-surface ${maximized ? 'absolute inset-0 z-20 border-t-0' : 'relative shrink-0 @min-[640px]:col-start-1 @min-[640px]:row-start-2'}`}
        >
          {!maximized && !collapsed && (
            <div
              role="separator"
              tabIndex={0}
              aria-label="调整结果区高度"
              aria-controls={id}
              aria-orientation="horizontal"
              aria-valuenow={size}
              aria-valuemin={minimum}
              aria-valuemax={maximum}
              aria-valuetext={`结果区占 ${formatNumber(size)}%`}
              title="拖动或按上下方向键调整高度，双击还原"
              className="group absolute inset-x-0 -top-2.5 z-10 flex h-5 cursor-row-resize touch-none items-center justify-center focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-accent"
              onPointerDown={(e) => {
                if (e.button === 0) e.currentTarget.setPointerCapture(e.pointerId)
              }}
              onPointerMove={(e) => {
                if (!e.currentTarget.hasPointerCapture(e.pointerId)) return
                const area = e.currentTarget.parentElement?.parentElement?.getBoundingClientRect()
                if (area?.height) resize(clamp(((area.bottom - e.clientY) / area.height) * 100))
              }}
              onDoubleClick={() => {
                resize(40)
              }}
              onKeyDown={(e) => {
                const next = new Map([
                  ['ArrowUp', size + 5],
                  ['ArrowDown', size - 5],
                  ['Home', minimum],
                  ['End', maximum],
                  ['Enter', 40],
                ]).get(e.key)
                if (next === undefined) return
                e.preventDefault()
                resize(clamp(next))
              }}
            >
              <span className="absolute inset-x-0 h-px bg-border group-hover:bg-accent" />
              <span className="relative h-1 w-12 rounded-sm bg-muted group-hover:bg-accent" />
            </div>
          )}
          {collapsed ? (
            <div className="flex h-9 items-center justify-between gap-2 px-3 text-xs">
              <div className="flex min-w-0 items-center gap-2">
                <PanelBottom size={14} className="shrink-0 text-muted" aria-hidden />
                <span className="shrink-0 font-semibold text-foreground">节点结果（已折叠）</span>
                {collapsedSummary && <span className="truncate text-muted tabular-nums">{collapsedSummary}</span>}
              </div>
              <div className="flex shrink-0 items-center gap-1">
                <Button size="sm" variant="ghost" isIconOnly aria-label="展开结果区" onPress={controls.toggleCollapsed}>
                  <ChevronUp size={15} aria-hidden />
                </Button>
                <Button
                  size="sm"
                  variant="ghost"
                  isIconOnly
                  aria-label="最大化结果区"
                  onPress={controls.toggleMaximized}
                >
                  <Maximize2 size={15} aria-hidden />
                </Button>
              </div>
            </div>
          ) : (
            <>
              {!hosted && (
                <div className="flex shrink-0 items-center justify-end gap-1 px-2 pt-1.5">
                  <Button
                    size="sm"
                    variant="ghost"
                    isIconOnly
                    aria-label="折叠结果区"
                    onPress={controls.toggleCollapsed}
                  >
                    <ChevronDown size={15} aria-hidden />
                  </Button>
                  <Button
                    size="sm"
                    variant="ghost"
                    isIconOnly
                    aria-label={maximized ? '还原结果区' : '最大化结果区'}
                    onPress={controls.toggleMaximized}
                  >
                    {maximized ? <Minimize2 size={15} aria-hidden /> : <Maximize2 size={15} aria-hidden />}
                  </Button>
                </div>
              )}
              {dock}
            </>
          )}
        </section>
      </div>
    </WorkbenchContext.Provider>
  )
}

function DockWindowActions() {
  const controls = useContext(WorkbenchContext)
  const setHosted = controls?.setHosted
  useLayoutEffect(() => {
    if (!setHosted) return
    setHosted(true)
    return () => {
      setHosted(false)
    }
  }, [setHosted])
  if (!controls) return null
  return (
    <div className="flex shrink-0 items-center gap-0.5">
      <Button
        size="sm"
        variant="ghost"
        isIconOnly
        className="size-7 min-w-7"
        aria-label={controls.collapsed ? '展开结果区' : '折叠结果区'}
        onPress={controls.toggleCollapsed}
      >
        {controls.collapsed ? <ChevronUp size={15} aria-hidden /> : <ChevronDown size={15} aria-hidden />}
      </Button>
      <Button
        size="sm"
        variant="ghost"
        isIconOnly
        className="size-7 min-w-7"
        aria-label={controls.maximized ? '还原结果区' : '最大化结果区'}
        onPress={controls.toggleMaximized}
      >
        {controls.maximized ? <Minimize2 size={15} aria-hidden /> : <Maximize2 size={15} aria-hidden />}
      </Button>
    </div>
  )
}

function resolveAdditiveColumns(plan: Draft['plan'], source: Step): ReadonlySet<string> | undefined {
  if (unconfigured(source)) return undefined
  let target: Step | undefined = source
  if (target.type === 'chart') {
    const upstreamEdge = plan.edges.find((item) => item.target === target?.id)
    target = upstreamEdge ? plan.nodes.find((item) => item.id === upstreamEdge.source) : undefined
  }
  if (
    !target ||
    target.type !== 'aggregate' ||
    unconfigured(target) ||
    !Array.isArray(target.config.measures) ||
    target.config.measures.length === 0
  ) {
    return undefined
  }
  return extractAdditiveAggregateColumns(plan, source.id)
}

interface Props {
  draft: Draft
  specs: Catalogue
  datasets: DatasetItem[]
  schema: Results
  results: Results
  inputEdge?: string
  inspectInput: (edge: string) => void
  select: (node: string, port: string) => void
  preview: (node: string, port: string) => void
  onExport?: (node: string, port: string) => void
  exportDisabled?: boolean
  onSaveDerived?: (node: string, port: string) => void
  saveDerivedDisabled?: boolean
  onOpenBranchCompare?: (leftKey?: string) => void
  locateNode?: (nodeId: string) => void
  onQuickChartChange?: (nodeId: string, patch: Partial<ChartConfig>) => void
  onCreateBranchFromSelection?: (nodeId: string, selection: ChartBranchSelection) => void
  diffContextBase?: Omit<
    NodeDiffPanelContext,
    | 'nodeId'
    | 'nodeType'
    | 'port'
    | 'hasExcelUpstream'
    | 'prepareExcelInputs'
    | 'hasPriorPreview'
    | 'isPriorSamplePreview'
  >
  prepareExcelForNode?: (nodeId: string) => Promise<PreparedExcelDiffInputs | null>
  inspectDiffApi?: InspectNodeDiffFn
  progress: NodeStatus[]
  stale: Set<string>
  candidate?: boolean
  running: boolean
  runPorts?: ReadonlyMap<string, unknown>
  failure?: 'failed' | 'cancelled'
  disabled: boolean
  hint?: string
}

export function ResultDock({
  draft,
  specs,
  datasets,
  schema,
  results,
  inputEdge,
  inspectInput,
  select,
  preview,
  onExport,
  exportDisabled = false,
  onSaveDerived,
  saveDerivedDisabled = false,
  onOpenBranchCompare,
  locateNode,
  onQuickChartChange,
  onCreateBranchFromSelection,
  diffContextBase,
  prepareExcelForNode,
  inspectDiffApi,
  progress,
  stale,
  candidate,
  running,
  runPorts,
  failure,
  disabled,
  hint,
}: Props) {
  const { plan, selected } = draft
  const [view, setView] = useState<ResultView>('数据')
  const [displayOverrides, setDisplayOverrides] = useState<Record<string, Display>>({})

  const nodeNames = useMemo(
    () => new Map(plan.nodes.map((n) => [n.id, nodeDisplayName(plan, n.id, specs)])),
    [plan, specs],
  )

  const node = plan.nodes.find((n) => n.id === selected)
  if (!node) {
    const resultEntries = Object.entries(results).flatMap(([portKey, portResult]) => {
      if (!portResult) return []
      const matchedNode = plan.nodes.find((n) => n.id === portResult.node_id)
      if (!matchedNode) return []
      const label = nodeNames.get(portResult.node_id) ?? portResult.node_id
      const isHidden = portResult.suppressed || Boolean(portResult.protected_display)
      const summary = isHidden
        ? '受保护结果'
        : portResult.schema_only
          ? `列结构（${formatNumber(Object.keys(portResult.columns).length)} 列）`
          : rowSummary(portResult)
      return [
        {
          key: portKey,
          nodeId: portResult.node_id,
          port: portResult.port,
          label,
          summary,
          cacheHit: Boolean(portResult.cache_hit),
        },
      ]
    })
    return (
      <div className="flex h-full min-h-0 min-w-0 flex-col">
        <div className="flex h-[38px] shrink-0 items-center justify-between gap-2 border-b border-separator px-3">
          <div className="flex min-w-0 items-center gap-2">
            <PanelBottom size={14} className="shrink-0 text-muted" aria-hidden />
            <h2 className="shrink-0 text-xs font-semibold text-foreground">节点结果</h2>
            {resultEntries.length > 0 ? (
              <span className="truncate text-xs text-muted tabular-nums">
                已产出 {formatNumber(resultEntries.length)} 个结果端口
              </span>
            ) : (
              progress.length > 0 && (
                <span className="truncate text-xs text-muted tabular-nums">
                  最近运行 {formatNumber(progress.length)} 个节点
                </span>
              )
            )}
          </div>
          <DockWindowActions />
        </div>
        {resultEntries.length > 0 || progress.length > 0 ? (
          <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain px-3 pb-3">
            {resultEntries.length > 0 && (
              <div className="mt-2 grid gap-1.5">
                <p className="text-xs font-medium text-muted">本次运行产出（点击可回到对应计算步骤）</p>
                <div className="grid grid-cols-1 gap-1.5 sm:grid-cols-2 lg:grid-cols-3">
                  {resultEntries.map((entry) => (
                    <div
                      key={entry.key}
                      className="flex items-center justify-between gap-2 rounded-md border border-separator bg-surface-secondary/30 px-2.5 py-2 text-xs"
                    >
                      <button
                        type="button"
                        onClick={() => {
                          select(entry.nodeId, entry.port)
                          locateNode?.(entry.nodeId)
                        }}
                        className="min-w-0 flex-1 text-start focus-visible:outline-2 focus-visible:outline-accent"
                      >
                        <div className="flex items-center gap-1.5">
                          <span className="truncate font-medium text-foreground" title={entry.label}>
                            {entry.label}
                          </span>
                          {entry.cacheHit && (
                            <Chip size="sm" variant="soft" color="success" className="h-4 shrink-0 px-1 text-[10px]">
                              缓存命中
                            </Chip>
                          )}
                        </div>
                        <div className="mt-0.5 truncate text-[11px] text-muted tabular-nums">{entry.summary}</div>
                      </button>
                      {locateNode && (
                        <Button
                          size="sm"
                          variant="outline"
                          className="h-6 shrink-0 gap-1 px-2 text-xs"
                          aria-label={`回到计算步骤 · 定位${entry.label}`}
                          onPress={() => {
                            select(entry.nodeId, entry.port)
                            locateNode(entry.nodeId)
                          }}
                        >
                          <Crosshair size={12} aria-hidden />
                          回到计算步骤
                        </Button>
                      )}
                    </div>
                  ))}
                </div>
              </div>
            )}
            {progress.length > 0 && (
              <RunProgressList progress={progress} nodeNames={nodeNames} locateNode={locateNode} />
            )}
          </div>
        ) : (
          <p className="m-auto px-3 pb-4 text-center text-xs text-muted">选择一个节点查看输入、输出和运行结果。</p>
        )}
      </div>
    )
  }

  const spec = specFor(specs, node.type)
  const nodeName = nodeDisplayName(plan, node.id, specs)
  const edges = incoming(plan, selected)
  const edge = edges.find((e) => e.id === inputEdge)
  const source = edge ? plan.nodes.find((n) => n.id === edge.source) : node
  if (!source) throw new Error('找不到输入端口的上游节点')
  const output = edge?.source_port ?? spec.outputs.find((p) => p.name === draft.port)?.name ?? spec.primary
  const key = address(source.id, output)
  const active = edge ? `in:${edge.id}` : `out:${output}`
  const info = structure(plan, source.id, datasets, schema, specs, output)
  const directResult = results[key]
  // 纯前端图表展示节点若尚未单独缓存结果，仅当轴/度量与上游维度严格满足后端 plan.py 规则时才复用上游汇总结果
  const reusedChartResult: PortResult | undefined = (() => {
    if (directResult || edge || source.type !== 'chart' || stale.has(source.id)) return undefined
    const upEdge = edges[0]
    if (!upEdge || stale.has(upEdge.source)) return undefined
    const upRes = results[address(upEdge.source, upEdge.source_port)]
    if (!upRes || upRes.schema_only || upRes.suppressed || upRes.protected_display) return undefined
    const upColNames = Object.keys(upRes.columns)
    const upAvailable = {
      dimensions: upRes.dimensions,
      measures: upColNames.filter((c) => !upRes.dimensions.includes(c)),
    }
    if (!isValidChartConfig(source.config, upAvailable)) return undefined
    return { ...upRes, node_id: source.id, port: output }
  })()
  const result = directResult ?? reusedChartResult
  const status = progress.find((n) => n.node_id === source.id)
  const origin = specFor(specs, source.type)
  const sourceName = nodeDisplayName(plan, source.id, specs)
  const sourcePort = origin.outputs.find((p) => p.name === output)
  const label = edge ? `${sourceName} · ${sourcePort?.label ?? output}` : nodeName
  const portInRun = !runPorts || runPorts.has(key)
  const scopedFailure = !result && portInRun ? failure : undefined
  const scopedWaiting = running && !result && !!status && portInRun
  const activeResult = result ?? schema[key]
  const showDiffTab = Boolean(diffContextBase && SUPPORTED_NODE_DIFF_TYPES.has(source.type))
  const visibleTabs = showDiffTab ? RESULT_VIEWS_WITH_DIFF : RESULT_VIEWS
  const effectiveView: ResultView = view === '差异核查' && !showDiffTab ? '数据' : view
  const nodeDiffContext: NodeDiffPanelContext | undefined =
    showDiffTab && diffContextBase
      ? {
          ...diffContextBase,
          nodeId: source.id,
          nodeType: source.type,
          port: output,
          hasExcelUpstream: safeAncestors(plan, source.id).some((n) => n.type === 'excel'),
          prepareExcelInputs: prepareExcelForNode,
          hasPriorPreview: Boolean(result && !result.schema_only),
          isPriorSamplePreview: Boolean(result && !result.schema_only && (result.truncated || Boolean(candidate))),
        }
      : undefined
  const hidden = activeResult?.suppressed || !!activeResult?.protected_display
  const summaryText =
    activeResult && !hidden && !info.personal && !activeResult.schema_only && !stale.has(source.id) && !scopedFailure
      ? rowSummary(activeResult)
      : ''
  const panelKey =
    source.type === 'chart'
      ? `chart:${source.config.chart_type ?? 'bar'}`
      : 'display' in source.config
        ? `display:${source.config.display ?? 'table'}`
        : 'default'
  const displayKey = `${active}:${key}:${panelKey}`
  const requestedDisplay = displayOverrides[displayKey] ?? defaultDisplayForNode(source, !!edge)
  const { switchable, issue, display, canToggleChartTable } = resolveDisplayControls({
    node: source,
    input: !!edge,
    personal: info.personal,
    grouped: info.grouped,
    result: activeResult,
    requested: requestedDisplay,
  })
  const setDisplay = (next: Display) => {
    setDisplayOverrides((prev) => ({ ...prev, [displayKey]: next }))
  }

  const ports = [
    ...spec.outputs.map((p) => ({
      id: `out:${p.name}`,
      label: `输出 · ${p.label === '输出' ? nodeName : p.label}`,
    })),
    ...edges.map((e) => {
      const input = spec.inputs.find((p) => p.name === e.target_port)
      const parent = plan.nodes.find((n) => n.id === e.source)
      const parentLabel = parent ? nodeDisplayName(plan, parent.id, specs) : undefined
      const name = input?.label === '输入' && parentLabel ? parentLabel : (input?.label ?? parentLabel)
      return {
        id: `in:${e.id}`,
        label: `输入 · ${name ?? e.target_port}${input?.multiple ? ` ${formatNumber(e.ordinal + 1)}` : ''}`,
      }
    }),
  ]

  return (
    <div className="flex min-h-0 min-w-0 flex-1 flex-col">
      {/* 唯一单行 Header（38px，ADR 0023）：左侧端口/视图/摘要/操作窄宽横向滚动可达，最右固定折叠与最大化入口 */}
      <div
        data-testid="result-dock-toolbar"
        className="flex h-[38px] shrink-0 items-center border-b border-separator bg-surface"
      >
        <h2 className="sr-only">
          {label} · {edge ? '输入来源' : '节点结果'}
        </h2>
        <div
          data-testid="result-dock-toolbar-scroll"
          className="flex h-full min-w-0 flex-1 items-center gap-2 overflow-x-auto px-2.5"
        >
          <Tabs
            key={selected}
            aria-label="节点端口"
            selectedKey={active}
            className="shrink-0"
            onSelectionChange={(id) => {
              const value = String(id)
              setView('数据')
              if (value.startsWith('in:')) inspectInput(value.slice(3))
              else select(selected, value.slice(4))
            }}
          >
            <Tabs.ListContainer>
              <Tabs.List aria-label="选择输入或输出端口" className="h-7 p-0.5">
                {ports.map((p) => (
                  <Tabs.Tab key={p.id} id={p.id} className="h-6 px-2 text-xs whitespace-nowrap">
                    {p.label}
                    <Tabs.Indicator />
                  </Tabs.Tab>
                ))}
              </Tabs.List>
            </Tabs.ListContainer>
          </Tabs>

          <span className="h-4 w-px shrink-0 bg-separator" aria-hidden />

          <Tabs
            aria-label="结果视图"
            selectedKey={effectiveView}
            className="shrink-0"
            onSelectionChange={(id) => {
              setView(String(id) as ResultView)
            }}
          >
            <Tabs.ListContainer>
              <Tabs.List aria-label="结果视图" className="h-7 p-0.5">
                {visibleTabs.map((tab) => (
                  <Tabs.Tab key={tab} id={tab} className="h-6 px-2 text-xs whitespace-nowrap">
                    {tab}
                    <Tabs.Indicator />
                  </Tabs.Tab>
                ))}
              </Tabs.List>
            </Tabs.ListContainer>
          </Tabs>

          <div className="flex min-w-0 flex-1 items-center gap-2 overflow-hidden">
            {summaryText && (
              <span className="truncate text-xs text-muted tabular-nums" title={summaryText}>
                {summaryText}
              </span>
            )}
            {Boolean(activeResult?.cache_hit) && !stale.has(source.id) && !scopedFailure && (
              <Chip
                size="sm"
                variant="soft"
                color="success"
                data-testid="node-cache-hit-badge"
                className="h-5 shrink-0 gap-1 px-1.5 text-[11px] whitespace-nowrap"
              >
                <Zap size={11} aria-hidden />
                增量缓存命中
              </Chip>
            )}
            {!!candidate && !!result && (
              <span
                role="status"
                className="shrink-0 rounded-sm bg-accent-soft px-1.5 py-0.5 text-[11px] whitespace-nowrap text-accent-soft-foreground"
              >
                候选预览 · 尚未正式保存
              </span>
            )}
          </div>

          <div className="flex shrink-0 items-center gap-1">
            {effectiveView === '数据' &&
              !edge &&
              source.type === 'chart' &&
              onQuickChartChange &&
              !disabled &&
              activeResult &&
              !hidden &&
              !info.personal &&
              !activeResult.schema_only &&
              info.grouped &&
              (() => {
                const colNames = Object.keys(activeResult.columns)
                const chartAvailable = {
                  dimensions: activeResult.dimensions,
                  measures: colNames.filter((c) => !activeResult.dimensions.includes(c)),
                }
                const quickOptions = (
                  [
                    { id: 'bar', label: '柱状' },
                    { id: 'line', label: '折线' },
                    { id: 'pie', label: '饼图' },
                    { id: 'table', label: '表格' },
                  ] as const
                ).filter((item) =>
                  isValidChartConfig({ ...source.config, chart_type: item.id, secondary_axis: null }, chartAvailable),
                )
                if (quickOptions.length === 0) return null
                return (
                  <div
                    className="flex items-center gap-0.5 rounded-md border border-separator/70 bg-surface-secondary/50 p-0.5"
                    role="group"
                    aria-label="快速切换图表类型"
                    data-testid="quick-chart-type-switcher"
                  >
                    {quickOptions.map((item) => {
                      const activeChartType = (source.config.chart_type ?? 'bar') === item.id
                      return (
                        <Button
                          key={item.id}
                          size="sm"
                          variant={activeChartType ? 'secondary' : 'ghost'}
                          className="h-5 px-1.5 text-xs"
                          aria-pressed={activeChartType}
                          data-testid={`quick-chart-type-${item.id}`}
                          onPress={() => {
                            setDisplay('chart')
                            onQuickChartChange(source.id, { chart_type: item.id, secondary_axis: null })
                          }}
                        >
                          {item.label}
                        </Button>
                      )
                    })}
                  </div>
                )
              })()}
            {effectiveView === '数据' && canToggleChartTable && (
              <Button
                size="sm"
                variant="secondary"
                className="h-6 px-2 text-xs"
                onPress={() => {
                  setDisplay(display === 'chart' ? 'table' : 'chart')
                }}
              >
                {display === 'chart' ? '查看数据表' : '返回图表'}
              </Button>
            )}
            {effectiveView === '数据' && switchable && (
              <div className="flex items-center gap-0.5 rounded-md border border-separator/70 bg-surface-secondary/50 p-0.5">
                {(['table', 'chart', 'pivot'] as const).map((mode) => (
                  <Button
                    key={mode}
                    size="sm"
                    variant={display === mode ? 'secondary' : 'ghost'}
                    className="h-5 px-1.5 text-xs"
                    aria-pressed={display === mode}
                    isDisabled={mode === 'pivot' && (!activeResult || !!issue)}
                    onPress={() => {
                      setDisplay(mode)
                    }}
                  >
                    {modes[mode]}
                  </Button>
                ))}
              </div>
            )}
            {locateNode && (
              <Button
                size="sm"
                variant="ghost"
                className="h-7 shrink-0 gap-1 px-2 text-xs whitespace-nowrap"
                aria-label={`回到计算步骤 · 定位${sourceName}`}
                onPress={() => {
                  locateNode(source.id)
                }}
              >
                <Crosshair size={13} aria-hidden />
                <span>回到计算步骤</span>
              </Button>
            )}
            <Button
              size="sm"
              variant="outline"
              className="h-7 shrink-0 px-2 text-xs whitespace-nowrap"
              isDisabled={disabled}
              onPress={() => {
                preview(source.id, output)
              }}
            >
              <Eye size={13} aria-hidden />
              {edge ? '预览上游' : '预览节点'}
            </Button>
            {onOpenBranchCompare && Object.values(results).filter(Boolean).length >= 2 && (
              <Button
                size="sm"
                variant="ghost"
                className="h-7 shrink-0 gap-1 px-2 text-xs whitespace-nowrap"
                aria-label="并排对比分支结果"
                onPress={() => {
                  onOpenBranchCompare(key)
                }}
              >
                <GitCompareArrows size={13} aria-hidden />
                分支对比
              </Button>
            )}
            {onSaveDerived && (
              <Button
                size="sm"
                variant="outline"
                className="h-7 shrink-0 gap-1 px-2 text-xs whitespace-nowrap"
                isDisabled={saveDerivedDisabled}
                aria-label={`将节点「${sourceName}」结果保存为派生数据集`}
                onPress={() => {
                  onSaveDerived(source.id, output)
                }}
              >
                <Database size={13} aria-hidden />
                存为派生集
              </Button>
            )}
            {onExport && (
              <Button
                size="sm"
                variant="outline"
                className="h-7 shrink-0 gap-1 px-2 text-xs whitespace-nowrap"
                isDisabled={exportDisabled}
                aria-label={`导出节点「${sourceName}」分析结果`}
                onPress={() => {
                  onExport(source.id, output)
                }}
              >
                <Download size={13} aria-hidden />
                导出结果
              </Button>
            )}
          </div>
        </div>
        <div
          data-testid="result-dock-window-actions"
          className="flex h-full shrink-0 items-center border-s border-separator/70 bg-surface px-1.5"
        >
          <DockWindowActions />
        </div>
      </div>

      {/* 内容区：直接紧贴单行 Header，最大化数据行数 */}
      <ResultPanel
        key={`${active}:${key}:${panelKey}`}
        embeddedHeader
        hideHeader
        view={effectiveView}
        onViewChange={setView}
        display={display}
        onDisplayChange={setDisplay}
        diffContext={nodeDiffContext}
        inspectDiffApi={inspectDiffApi}
        additiveColumns={resolveAdditiveColumns(plan, source)}
        onCreateBranchFromSelection={
          onCreateBranchFromSelection
            ? (selection) => {
                onCreateBranchFromSelection(source.id, selection)
              }
            : undefined
        }
        node={source}
        label={label}
        input={!!edge}
        personal={info.personal}
        grouped={info.grouped}
        result={activeResult}
        candidate={!!candidate && !!result}
        status={status}
        allProgress={progress}
        nodeNames={nodeNames}
        locateNode={locateNode}
        stale={stale.has(source.id)}
        waiting={scopedWaiting}
        failure={scopedFailure}
        run={() => {
          preview(source.id, output)
        }}
        disabled={disabled}
        hint={hint}
      />
    </div>
  )
}
