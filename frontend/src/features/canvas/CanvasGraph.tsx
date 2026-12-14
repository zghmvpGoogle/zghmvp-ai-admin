import { Button, Chip } from '@heroui/react'
import {
  AlertCircle,
  AlertTriangle,
  CheckCircle2,
  Clock,
  Crosshair,
  Eye,
  Grid2x2,
  LayoutDashboard,
  Loader2,
  Map as MapIcon,
  Redo2,
  Scan,
  SkipForward,
  SlidersHorizontal,
  Trash2,
  Undo2,
  X,
  XCircle,
  ZoomIn,
  ZoomOut,
} from 'lucide-react'
import { createElement, lazy, Suspense, useEffect, useMemo, useRef, useState } from 'react'
import type { CanvasItem, DatasetItem, NodeStatus, Plan, Position, Sentence } from '@/api/generated/model'
import { formatNumber } from '@/lib/format'
import { formatShortcut, isEditableShortcutTarget } from './commands'
import { InsightButton } from './InsightButton'
import {
  address,
  affectedByRemoveBranch,
  canConnect,
  connect,
  disconnect,
  isDatabaseInput,
  isSource,
  locate,
  needsConfirmation,
  nodeDisplayName,
  protection,
  rowSummary,
  unconfigured,
  type Draft,
  type Issue,
  type Link,
  type Results,
  type Step,
} from './model'
import { stateLabels } from './run'
import { iconFor, icons, specFor, type Catalogue, type Spec } from './schema'

export { icons }

export const NODE_CARD_WIDTH = 240
const BASE_HEADER_HEIGHT = 96
const INSIGHT_HEIGHT = 44
const SECTION_CHROME = 13
const INPUT_ROW_HEIGHT = 28
const OUTPUT_ROW_HEIGHT = 42
const ROW_GAP = 4

function NodeTypeIcon({ icon, type }: { icon?: string | null; type?: string }) {
  return createElement(iconFor(icon, type), { size: 15, className: 'shrink-0 text-link', 'aria-hidden': true })
}

export function nodeDimensions(
  node: Step,
  spec?: Spec,
  options?: { hasInsight?: boolean },
): { width: number; height: number } {
  const inputCount = spec
    ? spec.inputs.length
    : isSource(node)
      ? 0
      : node.type === 'join' || node.type === 'lookup'
        ? 2
        : 1
  const outputCount = spec ? spec.outputs.length : node.type === 'split' ? 2 : 1
  let height = BASE_HEADER_HEIGHT
  if (options?.hasInsight) height += INSIGHT_HEIGHT
  if (inputCount > 0) {
    height += SECTION_CHROME + inputCount * INPUT_ROW_HEIGHT + Math.max(0, inputCount - 1) * ROW_GAP
  }
  if (outputCount > 0) {
    height += SECTION_CHROME + outputCount * OUTPUT_ROW_HEIGHT + Math.max(0, outputCount - 1) * ROW_GAP
  }
  return { width: NODE_CARD_WIDTH, height }
}

export async function layout(plan: Plan, specs?: Catalogue, results?: Results) {
  const { default: ELK } = await import('elkjs/lib/elk.bundled.js')
  const result = await new ELK().layout({
    id: 'canvas',
    layoutOptions: {
      'elk.algorithm': 'layered',
      'elk.direction': 'RIGHT',
      'elk.layered.spacing.nodeNodeBetweenLayers': '64',
      'elk.spacing.nodeNode': '40',
    },
    children: plan.nodes.map((n) => {
      const spec = specs?.[n.type]
      const primary = spec?.primary ?? 'output'
      const output = results?.[address(n.id, primary)]
      const hasInsight = Boolean(!output?.schema_only && !output?.suppressed && output?.insight)
      return { id: n.id, ...nodeDimensions(n, spec, { hasInsight }) }
    }),
    edges: plan.edges.map((e) => ({ id: e.id, sources: [e.source], targets: [e.target] })),
  })
  return {
    ...plan,
    positions: Object.fromEntries(
      (result.children ?? []).map((n) => {
        if (n.x === undefined || n.y === undefined) throw new Error('自动布局未返回坐标')
        return [n.id, { x: Math.round(n.x), y: Math.round(n.y) }]
      }),
    ),
  }
}

interface Props {
  diff?: ReturnType<typeof import('./proposal').difference>
  fitRequest: number
  revealRequest?: { id: string }
  draft: Draft
  saved?: CanvasItem
  sqlPending?: string[]
  results: Results
  stale?: Set<string>
  progress: NodeStatus[]
  disabled: boolean
  select: (id: string, port?: string) => void
  onClearSelection?: () => void
  preview?: (id: string, port: string) => void
  edit: (draft: Draft) => void
  configure: (step: Step) => void
  onDeleteNode?: (nodeId: string, forceBranchDialog?: boolean) => void
  onAutoLayout?: () => void
  onUndo?: () => void
  onRedo?: () => void
  canUndo?: boolean
  canRedo?: boolean
  datasets: DatasetItem[]
  schema: Results
  issues: Issue[]
  drop: (spec: Spec, point: Position) => void
  specs: Catalogue
  onAnnounce?: (message: string) => void
}

type ContextMenuState =
  | { kind: 'node'; nodeId: string; x: number; y: number }
  | { kind: 'edge'; edgeId: string; x: number; y: number }
  | { kind: 'pane'; x: number; y: number }

function summary(n: Step, name: string, spec: Spec) {
  if (spec.privacy === 'source' || isDatabaseInput(n)) return name
  const entries = Object.entries(spec.form.properties)
  const config: Record<string, unknown> = { ...n.config }
  const values = entries.flatMap(([key, field]) => {
    const value = config[key]
    switch (field['x-widget']) {
      case 'columns':
        return Array.isArray(value) && value.length ? [value.join(' × ')] : ['全部汇总']
      case 'column':
      case 'param':
        return typeof value === 'string' ? [value] : []
      case 'mapping':
        return value && typeof value === 'object' ? [`保留 ${formatNumber(Object.keys(value).length)} 列`] : []
      case 'display':
        return typeof value === 'string' ? [field['x-labels']?.[value] ?? ''] : []
      default:
        return []
    }
  })
  return values.join(' · ') || spec.description
}

type StatusTone = 'error' | 'running' | 'stale' | 'warning' | 'success' | 'queued' | 'skipped' | 'idle'

function StatusIcon({ tone }: { tone: StatusTone }) {
  switch (tone) {
    case 'error':
      return <AlertCircle size={13} className="shrink-0 text-danger" aria-hidden />
    case 'running':
      return <Loader2 size={13} className="shrink-0 animate-spin text-accent motion-reduce:animate-none" aria-hidden />
    case 'stale':
    case 'warning':
      return <AlertTriangle size={13} className="shrink-0 text-warning-soft-foreground" aria-hidden />
    case 'success':
      return <CheckCircle2 size={13} className="shrink-0 text-success" aria-hidden />
    case 'queued':
      return <Clock size={13} className="shrink-0 text-muted" aria-hidden />
    case 'skipped':
      return <SkipForward size={13} className="shrink-0 text-muted" aria-hidden />
    default:
      return null
  }
}

const Flow = lazy(async () => {
  const stopFlowEvents = (el: HTMLDivElement | null) => {
    if (!el) return
    el.classList.add('nodrag', 'nopan')
  }

  const [
    {
      Background,
      BaseEdge,
      EdgeLabelRenderer,
      getBezierPath,
      Handle,
      MiniMap,
      Position,
      ReactFlow,
      useReactFlow,
      useReactFlowStoreApi,
      useUpdateNodeInternals,
      useViewportStore,
    },
  ] = await Promise.all([import('@xyflow/react'), import('@xyflow/react/base.css')])

  function DeletableEdge({
    id,
    sourceX,
    sourceY,
    targetX,
    targetY,
    sourcePosition,
    targetPosition,
    style,
    label,
    selected,
    data,
  }: {
    id: string
    sourceX: number
    sourceY: number
    targetX: number
    targetY: number
    sourcePosition: (typeof Position)[keyof typeof Position]
    targetPosition: (typeof Position)[keyof typeof Position]
    style?: React.CSSProperties
    label?: React.ReactNode
    selected?: boolean
    data?: { deletable?: boolean; onDeleteEdge?: (edgeId: string) => void }
  }) {
    const [edgePath, labelX, labelY] = getBezierPath({
      sourceX,
      sourceY,
      sourcePosition,
      targetX,
      targetY,
      targetPosition,
    })
    const showDelete = Boolean(selected && data?.deletable && data.onDeleteEdge)
    return (
      <>
        <BaseEdge id={id} path={edgePath} style={style} />
        {(label !== undefined || showDelete) && (
          <EdgeLabelRenderer>
            <div
              ref={stopFlowEvents}
              style={{
                position: 'absolute',
                transform: `translate(-50%, -50%) translate(${String(labelX)}px, ${String(labelY)}px)`,
                pointerEvents: 'all',
              }}
              onPointerDown={(e) => {
                e.stopPropagation()
              }}
              onMouseDown={(e) => {
                e.stopPropagation()
              }}
              className="flex items-center gap-1"
            >
              {label !== undefined && (
                <span className="rounded-sm border border-separator bg-surface px-1.5 py-0.5 text-[11px] font-medium text-foreground shadow-surface">
                  {label}
                </span>
              )}
              {showDelete && (
                <Button
                  size="sm"
                  variant="danger"
                  isIconOnly
                  className="size-5 min-w-5 rounded-full p-0"
                  aria-label="删除连线"
                  onPress={() => {
                    data?.onDeleteEdge?.(id)
                  }}
                >
                  <X size={12} aria-hidden />
                </Button>
              )}
            </div>
          </EdgeLabelRenderer>
        )}
      </>
    )
  }

  function Card({
    data,
  }: {
    data: {
      spec: Spec
      node: Step
      displayName: string
      size: { width: number; height: number }
      change?: string
      title: string
      status: string
      statusTone: StatusTone
      progress?: NodeStatus
      warning: boolean
      isStale: boolean
      active: boolean
      readOnly: boolean
      select: (id?: string, port?: string) => void
      activePort?: string
      configure: () => void
      onDelete?: () => void
      insight?: Sentence | null
      portSummary: Record<string, string>
      preview?: (port: string) => void
      issues: Issue[]
      pendingSource?: { nodeId: string; port: string }
      onHandleKeyConnect: (side: 'source' | 'target', nodeId: string, port: string) => void
    }
  }) {
    const { fitView } = useReactFlow()
    const updateNodeInternals = useUpdateNodeInternals()
    const hasError = data.issues.length > 0 || data.progress?.state === 'failed'
    const isRunning = data.progress?.state === 'running'

    useEffect(() => {
      if (typeof updateNodeInternals === 'function' && typeof window.DOMMatrixReadOnly === 'function') {
        updateNodeInternals(data.node.id)
      }
    }, [data.node.id, data.size.height, data.spec.inputs.length, data.spec.outputs.length, updateNodeInternals])

    const borderClass = hasError
      ? 'border-danger bg-danger-soft/10'
      : isRunning
        ? 'border-accent bg-accent-soft/10'
        : data.isStale
          ? 'border-warning bg-warning-soft/10'
          : data.active
            ? 'border-accent'
            : 'border-border'
    const selectedClass = data.active ? 'ring-2 ring-accent/40 ring-offset-1 ring-offset-background' : ''

    const handleClass =
      "rounded-full after:pointer-events-auto after:absolute after:top-1/2 after:left-1/2 after:size-6 after:-translate-1/2 after:rounded-full after:content-[''] focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent"

    return (
      <div
        style={{ width: data.size.width, minHeight: data.size.height }}
        className={`relative flex flex-col rounded-lg border bg-surface py-2 shadow-surface transition-colors hover:border-accent/70 ${borderClass} ${selectedClass}`}
      >
        {data.change && (
          <span
            className={`absolute -top-3 right-2 rounded-md px-2 text-xs font-semibold ${data.change === '删除' ? 'bg-danger-soft text-danger-soft-foreground' : data.change === '新增' ? 'bg-success-soft text-success-soft-foreground' : 'bg-accent-soft text-accent-soft-foreground'}`}
          >
            {data.change}
          </span>
        )}
        <div className="flex min-w-0 flex-col gap-1 px-3">
          <div className="flex h-7 min-w-0 items-center justify-between gap-1">
            <Button
              size="sm"
              variant="ghost"
              onPress={() => {
                data.select()
              }}
              className="h-7 min-w-0 flex-1 justify-start gap-1.5 px-0 font-semibold"
            >
              <NodeTypeIcon icon={data.spec.icon} type={data.node.type} />
              <span className="min-w-0 truncate text-sm" title={data.displayName}>
                {data.displayName}
              </span>
            </Button>
            <div className="flex shrink-0 items-center gap-1">
              {data.spec.deprecated && (
                <Chip size="sm" variant="soft" color="warning">
                  已弃用
                </Chip>
              )}
              {data.progress && (
                <Chip
                  size="sm"
                  variant="soft"
                  color={
                    data.progress.state === 'failed'
                      ? 'danger'
                      : data.progress.state === 'running'
                        ? 'accent'
                        : data.progress.state === 'succeeded'
                          ? 'success'
                          : 'default'
                  }
                  title={`耗时 ${formatNumber(data.progress.duration_ms)} 毫秒`}
                >
                  {data.progress.state === 'failed' && <XCircle size={12} className="me-0.5 inline" aria-hidden />}
                  {data.progress.error_code === 'ANALYSIS_TIMEOUT' ? '超时' : stateLabels[data.progress.state]}
                </Chip>
              )}
            </div>
          </div>
          <span className="h-5 truncate text-xs leading-5 text-foreground" title={data.title}>
            {data.title}
          </span>
          <div
            className={`flex h-5 min-w-0 items-center gap-1 text-xs leading-5 tabular-nums ${
              data.statusTone === 'error'
                ? 'font-medium text-danger'
                : data.statusTone === 'running'
                  ? 'font-medium text-accent'
                  : data.statusTone === 'stale' || data.statusTone === 'warning'
                    ? 'text-warning-soft-foreground'
                    : 'text-muted'
            }`}
            title={data.status}
          >
            <StatusIcon tone={data.statusTone} />
            <span className="min-w-0 truncate">{data.status}</span>
          </div>
          {data.insight && (
            <div className="mt-1">
              <InsightButton
                insight={data.insight}
                warning={data.warning}
                jump={(id) => {
                  data.select(id)
                  void fitView({ nodes: [{ id }], padding: 18, maxZoom: 1 })
                }}
              />
            </div>
          )}
        </div>
        {data.spec.inputs.length > 0 && (
          <div className="mt-1.5 flex flex-col gap-1 border-t border-separator/70 pt-1.5">
            {data.spec.inputs.map((p) => {
              const error = data.issues.some((i) => i.port === p.name)
              return (
                <div key={p.name} className="relative flex h-7 items-center px-3">
                  <Handle
                    id={p.name}
                    type="target"
                    position={Position.Left}
                    tabIndex={0}
                    role="button"
                    aria-label={`${data.displayName} · 输入端口 · ${p.label}${p.required ? '（必填）' : ''}`}
                    className={handleClass}
                    style={{
                      position: 'absolute',
                      left: -6,
                      top: '50%',
                      transform: 'translateY(-50%)',
                      background: error ? 'var(--danger)' : 'var(--muted)',
                      width: 12,
                      height: 12,
                    }}
                    onKeyDown={(event) => {
                      if (event.key === 'Enter' || event.key === ' ') {
                        event.preventDefault()
                        event.stopPropagation()
                        data.onHandleKeyConnect('target', data.node.id, p.name)
                      }
                    }}
                  />
                  <span className={`truncate text-xs ${error ? 'font-medium text-danger' : 'text-muted'}`}>
                    {p.label}
                    {p.required ? ' *' : ''}
                  </span>
                </div>
              )
            })}
          </div>
        )}
        {data.spec.outputs.length > 0 && (
          <div className="mt-1.5 flex flex-col gap-1 border-t border-separator/70 pt-1.5">
            {data.spec.outputs.map((p) => {
              const error = data.issues.some((i) => i.port === p.name)
              const isPendingSource = data.pendingSource?.nodeId === data.node.id && data.pendingSource.port === p.name
              return (
                <div key={p.name} className="relative flex h-[42px] min-w-0 items-center justify-between gap-1 px-3">
                  <div className="flex min-w-0 flex-1 flex-col">
                    <span className={`truncate text-xs ${error ? 'font-medium text-danger' : 'text-foreground'}`}>
                      {p.label}
                    </span>
                    <span
                      className="truncate text-xs text-muted tabular-nums"
                      title={data.portSummary[p.name] || '结构待确定'}
                    >
                      {data.portSummary[p.name] || '结构待确定'}
                    </span>
                  </div>
                  <Button
                    className="shrink-0"
                    data-preview
                    onPointerDown={(event) => {
                      event.stopPropagation()
                    }}
                    size="sm"
                    variant="ghost"
                    isIconOnly
                    aria-label={`预览${data.displayName}的${p.label}端口`}
                    isDisabled={!data.preview}
                    onPress={() => data.preview?.(p.name)}
                  >
                    <Eye size={14} aria-hidden />
                  </Button>
                  <Handle
                    id={p.name}
                    type="source"
                    position={Position.Right}
                    tabIndex={0}
                    role="button"
                    aria-pressed={isPendingSource}
                    aria-label={`${data.displayName} · 输出端口 · ${p.label}`}
                    className={handleClass}
                    style={{
                      position: 'absolute',
                      right: -6,
                      top: '50%',
                      transform: 'translateY(-50%)',
                      background: error ? 'var(--danger)' : isPendingSource ? 'var(--success)' : 'var(--accent)',
                      width: 12,
                      height: 12,
                    }}
                    onKeyDown={(event) => {
                      if (event.key === 'Enter' || event.key === ' ') {
                        event.preventDefault()
                        event.stopPropagation()
                        data.onHandleKeyConnect('source', data.node.id, p.name)
                      }
                    }}
                  />
                </div>
              )
            })}
          </div>
        )}
      </div>
    )
  }

  const nodeTypes = { step: Card }
  const edgeTypes = { default: DeletableEdge }

  function Navigation({
    fitRequest,
    revealRequest,
    snapToGrid,
    onToggleSnap,
    showMiniMap,
    onToggleMiniMap,
  }: Pick<Props, 'fitRequest' | 'revealRequest'> & {
    snapToGrid: boolean
    onToggleSnap: () => void
    showMiniMap: boolean
    onToggleMiniMap: () => void
  }) {
    const { fitView, getNodesBounds, zoomIn, zoomOut, zoomTo } = useReactFlow()
    const { viewportStore } = useReactFlowStoreApi()
    const lastReveal = useRef(revealRequest)
    const initialFitDone = useRef(false)
    const lastFitRequest = useRef(fitRequest)
    const width = useViewportStore((state) => state.width)
    const zoom = useViewportStore((state) => state.transform[2])

    // 仅在首次拿到有效宽度或收到显式 fitRequest 时适应画布；展开/收起侧栏导致 width 变化不重置用户视角。
    useEffect(() => {
      if (!width) return
      const isInitial = !initialFitDone.current
      const isExplicit = fitRequest !== lastFitRequest.current
      if (!isInitial && !isExplicit) return
      const frame = requestAnimationFrame(() => {
        initialFitDone.current = true
        lastFitRequest.current = fitRequest
        void fitView({ padding: 18, maxZoom: 1 })
      })
      return () => {
        cancelAnimationFrame(frame)
      }
    }, [fitView, fitRequest, width])

    // 仅响应手动展开或定位节点。等节点库占位和 React Flow 的尺寸观察器更新后再核对选中节点。
    useEffect(() => {
      if (!revealRequest?.id || lastReveal.current === revealRequest) return
      let frame = requestAnimationFrame(() => {
        frame = requestAnimationFrame(() => {
          lastReveal.current = revealRequest
          const {
            width: vpWidth,
            height,
            transform: [x, y, vpZoom],
          } = viewportStore.getState()
          const bounds = getNodesBounds([revealRequest.id])
          if (!bounds.width || !bounds.height) return
          const left = x + bounds.x * vpZoom
          const top = y + bounds.y * vpZoom
          if (
            left >= 0 &&
            top >= 0 &&
            left + bounds.width * vpZoom <= vpWidth &&
            top + bounds.height * vpZoom <= height
          )
            return
          void fitView({ nodes: [revealRequest], padding: 18, maxZoom: vpZoom })
        })
      })
      return () => {
        cancelAnimationFrame(frame)
      }
    }, [fitView, getNodesBounds, revealRequest, viewportStore])

    const zoomPercent = Math.round((typeof zoom === 'number' && Number.isFinite(zoom) ? zoom : 1) * 100)

    return (
      <div className="absolute bottom-2 left-2 z-10 flex items-center gap-0.5 rounded-md border border-separator bg-surface p-0.5 shadow-surface">
        <Button size="sm" variant="ghost" isIconOnly aria-label="缩小" onPress={() => void zoomOut()}>
          <ZoomOut size={14} aria-hidden />
        </Button>
        <Button
          size="sm"
          variant="ghost"
          className="h-6 min-w-11 px-1 text-xs text-muted tabular-nums"
          aria-label="重置缩放为 100%"
          onPress={() => {
            if (typeof zoomTo === 'function') void zoomTo(1)
            else void fitView({ padding: 18, maxZoom: 1 })
          }}
        >
          {zoomPercent}%
        </Button>
        <Button size="sm" variant="ghost" isIconOnly aria-label="放大" onPress={() => void zoomIn()}>
          <ZoomIn size={14} aria-hidden />
        </Button>
        <span className="mx-0.5 h-3.5 w-px bg-separator" aria-hidden />
        <Button
          size="sm"
          variant="ghost"
          isIconOnly
          aria-label="适应画布"
          onPress={() => void fitView({ padding: 18, maxZoom: 1 })}
        >
          <Scan size={14} aria-hidden />
        </Button>
        <Button
          size="sm"
          variant={snapToGrid ? 'secondary' : 'ghost'}
          isIconOnly
          aria-label="对齐网格"
          aria-pressed={snapToGrid}
          onPress={onToggleSnap}
        >
          <Grid2x2 size={14} aria-hidden />
        </Button>
        <Button
          size="sm"
          variant={showMiniMap ? 'secondary' : 'ghost'}
          isIconOnly
          aria-label={showMiniMap ? '隐藏缩略图' : '显示缩略图'}
          aria-pressed={showMiniMap}
          onPress={onToggleMiniMap}
        >
          <MapIcon size={14} aria-hidden />
        </Button>
      </div>
    )
  }

  function Graph({
    diff,
    specs,
    draft,
    fitRequest,
    revealRequest,
    saved,
    sqlPending,
    results,
    stale,
    progress,
    select,
    onClearSelection,
    preview,
    edit,
    disabled,
    configure,
    onDeleteNode,
    onAutoLayout,
    onUndo,
    onRedo,
    canUndo,
    canRedo,
    datasets,
    schema,
    issues,
    drop,
    onAnnounce,
  }: Props) {
    const { plan, selected } = draft
    const containerRef = useRef<HTMLDivElement>(null)
    const [moving, move] = useState<{ id: string; point: Position } | null>(null)
    const [snapToGrid, setSnapToGrid] = useState(false)
    const [miniMapOverride, setMiniMapOverride] = useState<boolean | null>(null)
    const [pendingSource, setPendingSource] = useState<{ nodeId: string; port: string }>()
    const [contextMenu, setContextMenu] = useState<ContextMenuState | null>(null)
    const draggingRef = useRef<string | null>(null)
    const reconnecting = useRef<string | undefined>(undefined)
    const [focused, focus] = useState<string>()
    const [flow, setFlow] = useState<{
      screenToFlowPosition: (point: Position) => Position
      fitView: (opts?: { nodes?: { id: string }[]; padding?: number; maxZoom?: number }) => Promise<boolean>
    }>()
    const valid = (link: Link, id?: string) => !disabled && canConnect(plan, link, { specs, datasets, schema }, id)
    const apply = (link: Link, id?: string) => {
      if (!valid(link, id)) return false
      edit({ ...draft, selected: link.target, port: undefined, plan: connect(plan, link, id) })
      return true
    }

    const deleteEdge = (edgeId: string) => {
      if (disabled || !plan.edges.some((e) => e.id === edgeId)) return
      edit({ ...draft, plan: disconnect(plan, edgeId) })
      focus(undefined)
      setContextMenu(null)
      onAnnounce?.('已删除连线')
    }

    useEffect(() => {
      if (!contextMenu) return
      const close = () => {
        setContextMenu(null)
      }
      const onKey = (event: KeyboardEvent) => {
        if (event.key === 'Escape') setContextMenu(null)
      }
      window.addEventListener('pointerdown', close)
      window.addEventListener('keydown', onKey)
      return () => {
        window.removeEventListener('pointerdown', close)
        window.removeEventListener('keydown', onKey)
      }
    }, [contextMenu])

    const openContextMenu = (
      event: MouseEvent | React.MouseEvent,
      menu: { kind: 'node'; nodeId: string } | { kind: 'edge'; edgeId: string } | { kind: 'pane' },
    ) => {
      event.preventDefault()
      event.stopPropagation()
      const rect = containerRef.current?.getBoundingClientRect()
      const rawX = rect ? event.clientX - rect.left : event.clientX
      const rawY = rect ? event.clientY - rect.top : event.clientY
      const maxX = rect ? Math.max(8, rect.width - 196) : rawX
      const maxY = rect ? Math.max(8, rect.height - 220) : rawY
      setContextMenu({
        ...menu,
        x: Math.max(8, Math.min(rawX, maxX)),
        y: Math.max(8, Math.min(rawY, maxY)),
      })
    }

    const handleKeyConnect = (side: 'source' | 'target', nodeId: string, port: string) => {
      if (disabled) return
      if (side === 'source') {
        setPendingSource((current) => {
          if (current?.nodeId === nodeId && current.port === port) {
            onAnnounce?.('已取消端口连线')
            return undefined
          }
          onAnnounce?.(
            `已选中 ${nodeDisplayName(plan, nodeId, specs)} 的输出端口，请聚焦目标节点的输入端口按回车完成连线`,
          )
          return { nodeId, port }
        })
        return
      }
      if (!pendingSource) {
        onAnnounce?.('请先在输出端口按回车选择连线起点')
        return
      }
      const linked = apply({
        source: pendingSource.nodeId,
        sourceHandle: pendingSource.port,
        target: nodeId,
        targetHandle: port,
      })
      onAnnounce?.(
        linked
          ? `已连接 ${nodeDisplayName(plan, pendingSource.nodeId, specs)} 到 ${nodeDisplayName(plan, nodeId, specs)}`
          : '无法建立连线，请检查端口类型和涉人保护规则',
      )
      setPendingSource(undefined)
    }

    const nodes = plan.nodes.map((node) => {
      const spec = specFor(specs, node.type)
      const displayName = nodeDisplayName(plan, node.id, specs)
      const problems = issues.filter(
        (i) => i.node_id === node.id || (i.code === 'unknown_output' && i.source_node_id === node.id),
      )
      const result = results[address(node.id, selected === node.id && draft.port ? draft.port : spec.primary)]
      const pending = needsConfirmation(node, saved) || (node.type === 'sql' && sqlPending?.includes(node.id))
      const run = progress.find((n) => n.node_id === node.id)
      const isStale = !!stale?.has(node.id)
      const insight =
        !pending && !problems.length && !result?.schema_only && !result?.suppressed ? result?.insight : null
      let status = '待运行'
      let statusTone: StatusTone = 'idle'
      if (problems.some((i) => i.code === 'required_input' || i.code === 'union_inputs')) {
        status = '待连线 · 请连接输入端口'
        statusTone = 'error'
      } else if (isDatabaseInput(node)) {
        status = '待选表 · 双击选择数据库外表'
        statusTone = 'warning'
      } else if (unconfigured(node)) {
        status = '待配置 · 双击配置'
        statusTone = 'warning'
      } else if (problems.some((i) => i.code === 'pending_upstream')) {
        status = '上游待配置'
        statusTone = 'warning'
      } else if (problems.length) {
        status = '请检查端口或配置'
        statusTone = 'error'
      } else if (pending) {
        status =
          node.type === 'sql' || (node.type === 'python' && node.config.code_source === 'ai_draft')
            ? 'AI 起草·待确认'
            : 'Python 待确认'
        statusTone = 'warning'
      } else if (isStale) {
        status = '结果已过期 · 请重新运行'
        statusTone = 'stale'
      } else if (result?.suppressed && !insight) {
        status = protection(result)
        statusTone = 'warning'
      } else if (result?.schema_only) {
        status = '仅列结构'
        statusTone = 'idle'
      } else if (run) {
        if (run.state === 'queued') {
          status = '等待上游执行'
          statusTone = 'queued'
        } else if (run.state === 'skipped') {
          status = '上游未完成，已跳过'
          statusTone = 'skipped'
        } else if (run.state === 'running') {
          status = '正在计算…'
          statusTone = 'running'
        } else if (run.state === 'failed') {
          status = run.error_code === 'ANALYSIS_TIMEOUT' ? '运行超时' : '运行失败'
          statusTone = 'error'
        } else if (run.state === 'cancelled') {
          status = '运行已取消'
          statusTone = 'idle'
        } else {
          status = `耗时 ${formatNumber(run.duration_ms)} 毫秒`
          statusTone = 'success'
        }
      } else if (result) {
        status = '已运行'
        statusTone = 'success'
      }

      const source = isSource(node) ? datasets.find((d) => d.id === node.config.dataset_id) : undefined
      const title = isDatabaseInput(node)
        ? '尚未绑定数据库外表'
        : unconfigured(node)
          ? spec.description
          : summary(node, source?.name ?? '数据集不可用', spec)
      const size = nodeDimensions(node, spec, { hasInsight: Boolean(insight) })

      return {
        id: node.id,
        selected: selected === node.id,
        className: [
          'rounded-lg focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent',
          diff?.nodes.has(node.id)
            ? `ring-2 ${diff.nodes.get(node.id) === '新增' ? 'ring-success' : diff.nodes.get(node.id) === '删除' ? 'ring-danger' : 'ring-accent'}`
            : undefined,
        ]
          .filter(Boolean)
          .join(' '),
        ariaLabel: [
          diff?.nodes.get(node.id),
          displayName,
          title,
          status,
          run && stateLabels[run.state],
          problems.length ? `存在 ${formatNumber(problems.length)} 项问题` : undefined,
          insight?.text,
        ]
          .filter(Boolean)
          .join('，'),
        type: 'step',
        position: moving?.id === node.id ? moving.point : locate(plan, node.id),
        ...size,
        measured: size,
        data: {
          change: diff?.nodes.get(node.id),
          displayName,
          size,
          readOnly: disabled,
          portSummary: Object.fromEntries(
            spec.outputs.map((p) => {
              const key = address(node.id, p.name)
              const output = results[key]
              const derived = schema[key]
              if (output?.suppressed || output?.protected_display) return [p.name, '结果受保护']
              if (output) {
                const cols = Object.keys(output.columns).length
                if (output.schema_only) return [p.name, `${formatNumber(cols)} 列 · 仅结构`]
                const rowsText = rowSummary(output) || `共 ${formatNumber(output.rows.length)} 行`
                return [p.name, `${formatNumber(cols)} 列 · ${rowsText}`]
              }
              if (derived) {
                const cols = Object.keys(derived.columns).length
                return [p.name, `${formatNumber(cols)} 列 · 待运行`]
              }
              return [p.name, '结构待确定']
            }),
          ),
          preview: preview
            ? (port: string) => {
                preview(node.id, port)
              }
            : undefined,
          configure: () => {
            configure(node)
          },
          onDelete: onDeleteNode
            ? () => {
                onDeleteNode(node.id)
              }
            : undefined,
          node,
          spec,
          title,
          status,
          statusTone,
          progress: run,
          issues: problems,
          warning: !!(pending || result?.suppressed || problems.length),
          isStale,
          active: selected === node.id,
          activePort: selected === node.id ? draft.port : undefined,
          insight,
          pendingSource,
          onHandleKeyConnect: handleKeyConnect,
          select: (id = node.id, nextPort?: string) => {
            select(id, nextPort)
          },
        },
      }
    })

    // 结构或自动保存状态更新不应在拖动途中替换连线锚点。
    const edges = useMemo(
      () =>
        plan.edges.map((e) => {
          const change = diff?.edges.get(e.id)
          const target = plan.nodes.find((n) => n.id === e.target)
          const multiple = target && specFor(specs, target.type).inputs.find((p) => p.name === e.target_port)?.multiple
          const sourceLabel = nodeDisplayName(plan, e.source, specs)
          const targetLabel = nodeDisplayName(plan, e.target, specs)
          return {
            ...e,
            sourceHandle: e.source_port,
            targetHandle: e.target_port,
            selected: focused === e.id,
            ariaLabel: `从 ${sourceLabel} 连接到 ${targetLabel}`,
            label: change ?? (multiple ? formatNumber(e.ordinal + 1) : undefined),
            data: {
              deletable: !disabled,
              onDeleteEdge: (edgeId: string) => {
                edit({ ...draft, plan: disconnect(plan, edgeId) })
                focus(undefined)
                onAnnounce?.('已删除连线')
              },
            },
            style: {
              strokeDasharray: change === '删除' ? '5 4' : undefined,
              stroke: change
                ? change === '新增'
                  ? 'var(--success)'
                  : change === '删除'
                    ? 'var(--danger)'
                    : 'var(--accent)'
                : issues.some((i) => i.edge_id === e.id)
                  ? 'var(--danger)'
                  : focused === e.id
                    ? 'var(--accent)'
                    : 'var(--muted)',
              strokeWidth: change || focused === e.id ? 2.5 : 1.6,
            },
          }
        }),
      [plan, specs, issues, focused, diff, disabled, draft, edit, onAnnounce],
    )

    const commitPosition = (id: string, point: Position) => {
      const nextPos = snapToGrid
        ? { x: Math.round(point.x / 20) * 20, y: Math.round(point.y / 20) * 20 }
        : { x: Math.round(point.x), y: Math.round(point.y) }
      const prev = locate(plan, id)
      if (prev.x === nextPos.x && prev.y === nextPos.y) return
      edit({
        ...draft,
        selected: id,
        port: id === draft.selected ? draft.port : undefined,
        plan: {
          ...plan,
          positions: { ...plan.positions, [id]: nextPos },
        },
      })
    }

    const showMiniMap = miniMapOverride ?? nodes.length > 4
    const activeNode = !diff && selected ? plan.nodes.find((n) => n.id === selected) : undefined
    const activeNodeSpec = activeNode ? specs[activeNode.type] : undefined
    const activeNodeName = activeNode ? nodeDisplayName(plan, activeNode.id, specs) : ''
    const menuNode = contextMenu?.kind === 'node' ? plan.nodes.find((n) => n.id === contextMenu.nodeId) : undefined
    const menuNodeSpec = menuNode ? specs[menuNode.type] : undefined
    const menuNodeHasDownstream = menuNode
      ? affectedByRemoveBranch(plan, menuNode.id).some((n) => n.id !== menuNode.id)
      : false

    return (
      <div
        ref={containerRef}
        className="relative h-full w-full min-w-0"
        onKeyDown={(event) => {
          if (event.nativeEvent.isComposing || isEditableShortcutTarget(event.target)) return
          if (event.key === 'Escape') {
            if (pendingSource) {
              setPendingSource(undefined)
              onAnnounce?.('已取消端口连线')
              return
            }
            if (contextMenu) {
              setContextMenu(null)
              return
            }
            if (focused) {
              focus(undefined)
              return
            }
            if (selected && onClearSelection) {
              onClearSelection()
            }
            return
          }
          if (event.key === 'Delete' || event.key === 'Backspace') {
            if (disabled) return
            if (focused && plan.edges.some((e) => e.id === focused)) {
              event.preventDefault()
              deleteEdge(focused)
              return
            }
            if (selected && onDeleteNode && plan.nodes.some((n) => n.id === selected)) {
              event.preventDefault()
              onDeleteNode(selected, event.shiftKey)
            }
          }
        }}
      >
        <ReactFlow
          nodes={nodes}
          edges={edges}
          onInit={(instance) => {
            setFlow(instance)
          }}
          onDragOver={(event) => {
            if (!disabled && flow && event.dataTransfer.types.includes('application/x-canvas-node'))
              event.preventDefault()
          }}
          onDrop={(event) => {
            event.preventDefault()
            const type = event.dataTransfer.getData('application/x-canvas-node')
            const spec = specs[type]
            if (!disabled && flow && spec?.can_add)
              drop(spec, flow.screenToFlowPosition({ x: event.clientX, y: event.clientY }))
          }}
          onNodesChange={(changes) => {
            for (const change of changes) {
              if (change.type === 'select' && change.selected) {
                focus(undefined)
                if (change.id !== selected) select(change.id)
              } else if (
                change.type === 'position' &&
                !disabled &&
                change.position &&
                !change.dragging &&
                draggingRef.current !== change.id
              ) {
                commitPosition(change.id, change.position)
              }
            }
          }}
          onEdgesChange={(changes) => {
            for (const change of changes) {
              if (change.type === 'select') {
                focus(change.selected ? change.id : undefined)
              }
            }
          }}
          onEdgeClick={(_, edge) => {
            setContextMenu(null)
            focus(edge.id)
          }}
          onPaneClick={() => {
            setContextMenu(null)
            focus(undefined)
            setPendingSource(undefined)
            onClearSelection?.()
          }}
          onNodeContextMenu={(event, n) => {
            focus(undefined)
            if (n.id !== selected) select(n.id)
            openContextMenu(event, { kind: 'node', nodeId: n.id })
          }}
          onEdgeContextMenu={(event, edge) => {
            focus(edge.id)
            openContextMenu(event, { kind: 'edge', edgeId: edge.id })
          }}
          onPaneContextMenu={(event) => {
            openContextMenu(event, { kind: 'pane' })
          }}
          edgesReconnectable={!disabled}
          nodeTypes={nodeTypes}
          edgeTypes={edgeTypes}
          nodesDraggable={!disabled}
          nodesConnectable={!disabled}
          snapToGrid={snapToGrid}
          snapGrid={[20, 20]}
          deleteKeyCode={null}
          edgesFocusable
          nodesFocusable
          ariaLabelConfig={{
            'node.a11yDescription.default':
              '按回车选中节点，按方向键移动节点，按 Shift 加方向键大步移动，双击配置，按 Delete 或 Backspace 删除',
            'node.a11yDescription.keyboardDisabled': '按回车选中节点',
            'node.a11yDescription.ariaLiveMessage': ({ direction, x, y }) =>
              `已向${direction === 'left' ? '左' : direction === 'right' ? '右' : direction === 'up' ? '上' : '下'}移动至横坐标 ${String(Math.round(x))}，纵坐标 ${String(Math.round(y))}`,
            'edge.a11yDescription.default': '按 Delete 或 Backspace 删除选中连线',
            'controls.ariaLabel': '画布缩放与对齐控制',
            'handle.ariaLabel': '节点连接端口',
            'minimap.ariaLabel': '画布缩略图',
          }}
          fitViewOptions={{ padding: 18, maxZoom: 1 }}
          minZoom={0.08}
          maxZoom={2}
          fitView
          onNodeClick={(event, n) => {
            setContextMenu(null)
            focus(undefined)
            if (event.target instanceof Element && event.target.closest('[data-insight], [data-preview]')) return
            select(n.id, n.id === selected ? draft.port : undefined)
          }}
          onNodeDoubleClick={(event, n) => {
            if (
              event.target instanceof Element &&
              event.target.closest('[data-insight], [data-preview], .react-flow__handle')
            )
              return
            configure(n.data.node)
          }}
          onNodeDragStart={(_, n) => {
            setContextMenu(null)
            draggingRef.current = n.id
          }}
          onNodeDrag={(_, n) => {
            move({ id: n.id, point: n.position })
          }}
          onNodeDragStop={(_, n) => {
            draggingRef.current = null
            move(null)
            commitPosition(n.id, n.position)
          }}
          isValidConnection={(e) => valid(e, reconnecting.current)}
          onConnect={(e) => {
            apply(e)
          }}
          onReconnectStart={(_, e) => {
            reconnecting.current = e.id
          }}
          onReconnect={(e, link) => {
            apply(link, e.id)
          }}
          onReconnectEnd={() => {
            reconnecting.current = undefined
          }}
        >
          <Background color="var(--border)" gap={20} size={1} />
          <Navigation
            fitRequest={fitRequest}
            revealRequest={revealRequest}
            snapToGrid={snapToGrid}
            showMiniMap={showMiniMap}
            onToggleMiniMap={() => {
              setMiniMapOverride((prev) => !(prev ?? nodes.length > 4))
            }}
            onToggleSnap={() => {
              setSnapToGrid((prev) => {
                onAnnounce?.(!prev ? '已开启网格对齐' : '已关闭网格对齐')
                return !prev
              })
            }}
          />
          {showMiniMap && (
            <MiniMap
              pannable
              zoomable
              className="rounded-md border border-separator shadow-surface"
              style={{ width: 140, height: 88, background: 'var(--surface)' }}
              nodeColor={(n) => {
                const nodeData = n.data as { issues?: Issue[]; progress?: NodeStatus; active?: boolean } | undefined
                if (nodeData?.issues?.length || nodeData?.progress?.state === 'failed') return 'var(--danger)'
                if (nodeData?.active) return 'var(--accent)'
                return 'var(--muted)'
              }}
              maskColor="color-mix(in oklch, var(--background) 68%, transparent)"
              maskStrokeColor="var(--accent)"
              maskStrokeWidth={1.5}
              ariaLabel="画布缩略图"
            />
          )}
        </ReactFlow>

        {activeNode && activeNodeSpec && (
          <div className="pointer-events-none absolute inset-x-0 top-2 z-20 flex justify-center px-3">
            <div
              ref={stopFlowEvents}
              role="toolbar"
              aria-label={`${activeNodeName} 快捷操作`}
              onPointerDown={(e) => {
                e.stopPropagation()
              }}
              onMouseDown={(e) => {
                e.stopPropagation()
              }}
              className="pointer-events-auto flex max-w-full items-center gap-0.5 overflow-x-auto rounded-md border border-separator bg-overlay/95 px-1.5 py-0.5 shadow-overlay backdrop-blur-xs"
            >
              <span className="max-w-36 truncate px-1 text-xs font-medium text-foreground" title={activeNodeName}>
                {activeNodeName}
              </span>
              {activeNodeSpec.outputs.length > 1 && (
                <>
                  <span className="mx-0.5 h-3.5 w-px shrink-0 bg-separator" aria-hidden />
                  {activeNodeSpec.outputs.map((p) => {
                    const isCurrent = (draft.port ?? activeNodeSpec.primary) === p.name
                    return (
                      <Button
                        key={p.name}
                        size="sm"
                        variant={isCurrent ? 'secondary' : 'ghost'}
                        className="h-6 shrink-0 px-1.5 text-xs"
                        aria-pressed={isCurrent}
                        onPress={() => {
                          select(activeNode.id, p.name)
                        }}
                      >
                        {p.label}
                      </Button>
                    )
                  })}
                </>
              )}
              <span className="mx-0.5 h-3.5 w-px shrink-0 bg-separator" aria-hidden />
              <Button
                size="sm"
                variant="ghost"
                isIconOnly
                className="size-6 min-w-6 shrink-0"
                aria-label={`预览${activeNodeName}`}
                isDisabled={!preview}
                onPress={() => {
                  preview?.(activeNode.id, draft.port ?? activeNodeSpec.primary)
                }}
              >
                <Eye size={13} aria-hidden />
              </Button>
              <Button
                size="sm"
                variant="ghost"
                className="h-6 shrink-0 gap-1 px-1.5 text-xs"
                aria-label={disabled ? '查看节点' : '配置节点'}
                onPress={() => {
                  configure(activeNode)
                }}
              >
                <SlidersHorizontal size={12} aria-hidden />
                <span>{disabled ? '查看' : '配置'}</span>
              </Button>
              {!disabled && onDeleteNode && (
                <Button
                  size="sm"
                  variant="ghost"
                  isIconOnly
                  className="size-6 min-w-6 shrink-0 text-danger"
                  aria-label="删除节点"
                  onPress={() => {
                    onDeleteNode(activeNode.id)
                  }}
                >
                  <Trash2 size={13} aria-hidden />
                </Button>
              )}
            </div>
          </div>
        )}

        {contextMenu && (
          <div
            ref={stopFlowEvents}
            role="menu"
            aria-label="画布右键菜单"
            style={{ left: contextMenu.x, top: contextMenu.y }}
            onPointerDown={(event) => {
              event.stopPropagation()
            }}
            className="absolute z-30 min-w-[184px] rounded-md border border-separator bg-overlay p-1 text-xs shadow-overlay"
          >
            {contextMenu.kind === 'node' && menuNode && (
              <>
                <button
                  type="button"
                  role="menuitem"
                  className="flex w-full items-center gap-2 rounded-sm px-2 py-1.5 text-start text-foreground hover:bg-surface-secondary focus-visible:outline-2 focus-visible:outline-accent"
                  onClick={() => {
                    setContextMenu(null)
                    configure(menuNode)
                  }}
                >
                  <SlidersHorizontal size={13} className="shrink-0 text-muted" aria-hidden />
                  <span className="flex-1">{disabled ? '查看节点' : '配置节点'}</span>
                  <span className="text-[11px] text-muted">双击</span>
                </button>
                <button
                  type="button"
                  role="menuitem"
                  disabled={!preview || !menuNodeSpec}
                  className="flex w-full items-center gap-2 rounded-sm px-2 py-1.5 text-start text-foreground hover:bg-surface-secondary disabled:cursor-not-allowed disabled:opacity-45"
                  onClick={() => {
                    setContextMenu(null)
                    if (preview && menuNodeSpec) preview(menuNode.id, menuNodeSpec.primary)
                  }}
                >
                  <Eye size={13} className="shrink-0 text-muted" aria-hidden />
                  <span className="flex-1">预览此节点</span>
                </button>
                <button
                  type="button"
                  role="menuitem"
                  className="flex w-full items-center gap-2 rounded-sm px-2 py-1.5 text-start text-foreground hover:bg-surface-secondary"
                  onClick={() => {
                    setContextMenu(null)
                    void flow?.fitView({ nodes: [{ id: menuNode.id }], padding: 18, maxZoom: 1 })
                  }}
                >
                  <Crosshair size={13} className="shrink-0 text-muted" aria-hidden />
                  <span className="flex-1">居中定位</span>
                </button>
                {!disabled && onDeleteNode && (
                  <>
                    <div role="separator" className="my-1 h-px bg-separator" />
                    <button
                      type="button"
                      role="menuitem"
                      className="flex w-full items-center gap-2 rounded-sm px-2 py-1.5 text-start text-danger hover:bg-danger-soft/40"
                      onClick={() => {
                        setContextMenu(null)
                        onDeleteNode(menuNode.id, false)
                      }}
                    >
                      <Trash2 size={13} className="shrink-0" aria-hidden />
                      <span className="flex-1">删除节点</span>
                      <span className="text-[11px] opacity-75">Del</span>
                    </button>
                    {menuNodeHasDownstream && (
                      <button
                        type="button"
                        role="menuitem"
                        className="flex w-full items-center gap-2 rounded-sm px-2 py-1.5 text-start text-danger hover:bg-danger-soft/40"
                        onClick={() => {
                          setContextMenu(null)
                          onDeleteNode(menuNode.id, true)
                        }}
                      >
                        <Trash2 size={13} className="shrink-0" aria-hidden />
                        <span className="flex-1">删除整条分支…</span>
                        <span className="text-[11px] opacity-75">{formatShortcut('⇧Del')}</span>
                      </button>
                    )}
                  </>
                )}
              </>
            )}

            {contextMenu.kind === 'edge' && (
              <button
                type="button"
                role="menuitem"
                disabled={disabled}
                className="flex w-full items-center gap-2 rounded-sm px-2 py-1.5 text-start text-danger hover:bg-danger-soft/40 disabled:cursor-not-allowed disabled:opacity-45"
                onClick={() => {
                  deleteEdge(contextMenu.edgeId)
                }}
              >
                <Trash2 size={13} className="shrink-0" aria-hidden />
                <span className="flex-1">删除连线</span>
                <span className="text-[11px] opacity-75">Del</span>
              </button>
            )}

            {contextMenu.kind === 'pane' && (
              <>
                {!disabled && onAutoLayout && (
                  <button
                    type="button"
                    role="menuitem"
                    className="flex w-full items-center gap-2 rounded-sm px-2 py-1.5 text-start text-foreground hover:bg-surface-secondary"
                    onClick={() => {
                      setContextMenu(null)
                      onAutoLayout()
                    }}
                  >
                    <LayoutDashboard size={13} className="shrink-0 text-muted" aria-hidden />
                    <span className="flex-1">自动布局</span>
                  </button>
                )}
                <button
                  type="button"
                  role="menuitem"
                  className="flex w-full items-center gap-2 rounded-sm px-2 py-1.5 text-start text-foreground hover:bg-surface-secondary"
                  onClick={() => {
                    setContextMenu(null)
                    void flow?.fitView({ padding: 18, maxZoom: 1 })
                  }}
                >
                  <Scan size={13} className="shrink-0 text-muted" aria-hidden />
                  <span className="flex-1">适应画布</span>
                  <span className="text-[11px] text-muted">{formatShortcut('⇧1')}</span>
                </button>
                {!disabled && (onUndo || onRedo) && (
                  <>
                    <div role="separator" className="my-1 h-px bg-separator" />
                    <button
                      type="button"
                      role="menuitem"
                      disabled={!canUndo}
                      className="flex w-full items-center gap-2 rounded-sm px-2 py-1.5 text-start text-foreground hover:bg-surface-secondary disabled:cursor-not-allowed disabled:opacity-45"
                      onClick={() => {
                        setContextMenu(null)
                        onUndo?.()
                      }}
                    >
                      <Undo2 size={13} className="shrink-0 text-muted" aria-hidden />
                      <span className="flex-1">撤销</span>
                      <span className="text-[11px] text-muted">{formatShortcut('⌘Z')}</span>
                    </button>
                    <button
                      type="button"
                      role="menuitem"
                      disabled={!canRedo}
                      className="flex w-full items-center gap-2 rounded-sm px-2 py-1.5 text-start text-foreground hover:bg-surface-secondary disabled:cursor-not-allowed disabled:opacity-45"
                      onClick={() => {
                        setContextMenu(null)
                        onRedo?.()
                      }}
                    >
                      <Redo2 size={13} className="shrink-0 text-muted" aria-hidden />
                      <span className="flex-1">重做</span>
                      <span className="text-[11px] text-muted">{formatShortcut('⇧⌘Z')}</span>
                    </button>
                  </>
                )}
              </>
            )}
          </div>
        )}
      </div>
    )
  }

  return { default: Graph }
})

export function CanvasGraph(props: Props) {
  return (
    <Suspense fallback={<p className="p-4 text-sm text-muted">正在加载画布…</p>}>
      <Flow {...props} />
    </Suspense>
  )
}
