import { Button, Tabs } from '@heroui/react'
import { ChevronDown, ChevronUp, Crosshair, Maximize2, Minimize2, PanelBottom } from 'lucide-react'
import { createContext, useContext, useId, useLayoutEffect, useState, type ReactNode } from 'react'
import type { DatasetItem, NodeStatus } from '@/api/generated/model'
import { formatNumber } from '@/lib/format'
import { address, incoming, nodeDisplayName, rowSummary, structure, type Draft, type Results } from './model'
import { specFor, type Catalogue } from './schema'
import { ResultPanel } from './ResultPanel'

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

// 最大化只覆盖工作区，保留画布实例、相机、面板高度与键盘焦点。
export function Workbench({ children, dock }: { children: ReactNode; dock: ReactNode }) {
  const [size, resize] = useState(40)
  const [maximized, maximize] = useState(false)
  const [collapsed, setCollapsed] = useState(false)
  const [hosted, setHosted] = useState(false)
  const id = useId()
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
      <div className="relative flex min-h-[460px] min-w-0 flex-1 flex-col overflow-hidden rounded-lg border border-separator bg-surface shadow-surface">
        <div inert={maximized} className="flex min-h-0 min-w-0 flex-1">
          {children}
        </div>
        <section
          id={id}
          aria-label="节点结果"
          style={maximized ? undefined : collapsed ? { flexBasis: 'auto' } : { flexBasis: `${String(size)}%` }}
          className={`flex min-h-0 min-w-0 flex-col border-t border-separator bg-surface ${maximized ? 'absolute inset-0 z-20 border-t-0' : 'relative shrink-0'}`}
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
              className="group absolute inset-x-0 -top-3 z-10 flex h-6 cursor-row-resize touch-none items-center justify-center focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-accent"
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
            <div className="flex items-center justify-between gap-2 px-3 py-1.5 text-sm">
              <span className="flex items-center gap-1.5 font-semibold">
                <PanelBottom size={15} aria-hidden />
                节点结果（已折叠）
              </span>
              <div className="flex items-center gap-1">
                <Button size="sm" variant="ghost" isIconOnly aria-label="展开结果区" onPress={controls.toggleCollapsed}>
                  <ChevronUp size={16} aria-hidden />
                </Button>
                <Button
                  size="sm"
                  variant="ghost"
                  isIconOnly
                  aria-label="最大化结果区"
                  onPress={controls.toggleMaximized}
                >
                  <Maximize2 size={16} aria-hidden />
                </Button>
              </div>
            </div>
          ) : (
            <>
              {!hosted && (
                <div className="flex shrink-0 items-center justify-end gap-1 px-2 pt-2">
                  <Button
                    size="sm"
                    variant="ghost"
                    isIconOnly
                    aria-label="折叠结果区"
                    onPress={controls.toggleCollapsed}
                  >
                    <ChevronDown size={16} aria-hidden />
                  </Button>
                  <Button
                    size="sm"
                    variant="ghost"
                    isIconOnly
                    aria-label={maximized ? '还原结果区' : '最大化结果区'}
                    onPress={controls.toggleMaximized}
                  >
                    {maximized ? <Minimize2 size={16} aria-hidden /> : <Maximize2 size={16} aria-hidden />}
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
    <div className="flex shrink-0 items-center gap-1">
      <Button
        size="sm"
        variant="ghost"
        isIconOnly
        aria-label={controls.collapsed ? '展开结果区' : '折叠结果区'}
        onPress={controls.toggleCollapsed}
      >
        {controls.collapsed ? <ChevronUp size={16} aria-hidden /> : <ChevronDown size={16} aria-hidden />}
      </Button>
      <Button
        size="sm"
        variant="ghost"
        isIconOnly
        aria-label={controls.maximized ? '还原结果区' : '最大化结果区'}
        onPress={controls.toggleMaximized}
      >
        {controls.maximized ? <Minimize2 size={16} aria-hidden /> : <Maximize2 size={16} aria-hidden />}
      </Button>
    </div>
  )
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
  locateNode?: (nodeId: string) => void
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
  locateNode,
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
  const node = plan.nodes.find((n) => n.id === selected)
  if (!node)
    return (
      <div className="flex h-full min-h-0 min-w-0 flex-col">
        <div className="flex shrink-0 items-center justify-between gap-2 border-b border-separator px-3 py-2">
          <h2 className="flex items-center gap-2 text-sm font-semibold">
            <PanelBottom size={16} aria-hidden />
            节点结果
          </h2>
          <DockWindowActions />
        </div>
        <p className="m-auto px-3 pb-6 text-center text-sm text-muted">选择一个节点查看输入、输出和运行结果。</p>
      </div>
    )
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
  const result = results[key]
  const status = progress.find((n) => n.node_id === source.id)
  const origin = specFor(specs, source.type)
  const sourceName = nodeDisplayName(plan, source.id, specs)
  const sourcePort = origin.outputs.find((p) => p.name === output)
  const label = edge ? `${sourceName} · ${sourcePort?.label ?? output}` : nodeName
  const portInRun = !runPorts || runPorts.has(key)
  const scopedFailure = !result && portInRun ? failure : undefined
  const scopedWaiting = running && !result && !!status && portInRun
  const activeResult = result ?? schema[key]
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
      {/* 层级 1：标题行（固定不滚动） */}
      <div className="flex shrink-0 flex-wrap items-center gap-2 border-b border-separator px-3 py-2">
        <h2 className="min-w-0 text-sm font-semibold wrap-anywhere">
          {label} · {edge ? '输入来源' : '节点结果'}
        </h2>
        {summaryText && <span className="text-xs text-muted tabular-nums">{summaryText}</span>}
        {!!candidate && !!result && (
          <span role="status" className="rounded-sm bg-accent-soft px-2 py-0.5 text-xs text-accent-soft-foreground">
            候选预览 · 尚未正式保存
          </span>
        )}
        <div className="ms-auto flex flex-wrap items-center gap-1">
          {locateNode && (
            <Button
              size="sm"
              variant="ghost"
              aria-label={`定位${sourceName}`}
              onPress={() => {
                locateNode(source.id)
              }}
            >
              <Crosshair size={14} aria-hidden />
              定位节点
            </Button>
          )}
          <Button
            size="sm"
            variant="outline"
            isDisabled={disabled}
            onPress={() => {
              preview(source.id, output)
            }}
          >
            {edge ? '预览上游端口' : '预览节点'}
          </Button>
          <DockWindowActions />
        </div>
      </div>

      {/* 层级 2：端口选择 + 层级 3 & 4：视图 Tabs 与单一滚动内容区 */}
      <Tabs
        key={selected}
        aria-label="节点端口"
        selectedKey={active}
        className="flex min-h-0 min-w-0 flex-1 flex-col gap-0"
        onSelectionChange={(id) => {
          const value = String(id)
          if (value.startsWith('in:')) inspectInput(value.slice(3))
          else select(selected, value.slice(4))
        }}
      >
        <div className="shrink-0 border-b border-separator/60 px-3 py-1.5">
          <Tabs.ListContainer className="w-fit max-w-full">
            <Tabs.List aria-label="选择输入或输出端口">
              {ports.map((p) => (
                <Tabs.Tab key={p.id} id={p.id} className="text-xs whitespace-nowrap">
                  {p.label}
                  <Tabs.Indicator />
                </Tabs.Tab>
              ))}
            </Tabs.List>
          </Tabs.ListContainer>
        </div>
        <Tabs.Panel
          key={`${active}:${key}`}
          id={active}
          className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden px-3 pt-2 pb-3"
        >
          <ResultPanel
            key={panelKey}
            hideHeader
            node={source}
            label={label}
            input={!!edge}
            personal={info.personal}
            grouped={info.grouped}
            result={activeResult}
            candidate={!!candidate && !!result}
            status={status}
            stale={stale.has(source.id)}
            waiting={scopedWaiting}
            failure={scopedFailure}
            run={() => {
              preview(source.id, output)
            }}
            disabled={disabled}
            hint={hint}
          />
        </Tabs.Panel>
      </Tabs>
    </div>
  )
}
