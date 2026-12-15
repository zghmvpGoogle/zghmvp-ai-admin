import { Button, Chip, InputGroup } from '@heroui/react'
import {
  AlertCircle,
  AlertTriangle,
  AlignCenterHorizontal,
  AlignCenterVertical,
  AlignEndHorizontal,
  AlignEndVertical,
  AlignHorizontalSpaceAround,
  AlignStartHorizontal,
  AlignStartVertical,
  AlignVerticalSpaceAround,
  CheckCircle2,
  Clock,
  Copy,
  Crosshair,
  Eye,
  Grid2x2,
  LayoutDashboard,
  Loader2,
  Map as MapIcon,
  Plus,
  Redo2,
  Scan,
  Search,
  SkipForward,
  SlidersHorizontal,
  Sparkles,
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
import {
  address,
  affectedByRemoveBranch,
  alignNodes,
  canConnect,
  canConnectReason,
  connect,
  disconnect,
  distributeNodes,
  duplicateNodes,
  excelColumnsOf,
  insertNodeOnEdge,
  isDatabaseInput,
  isSource,
  locate,
  needsConfirmation,
  nodeDisplayName,
  placeNode,
  protection,
  removeNodes,
  rowSummary,
  structure,
  unconfigured,
  type AlignMode,
  type Draft,
  type Issue,
  type Link,
  type Results,
  type Step,
} from './model'
import { stateLabels } from './run'
import { allowed, iconFor, icons, specFor, type Catalogue, type Spec } from './schema'

export { icons }

export const NODE_CARD_WIDTH = 220
const BASE_HEADER_HEIGHT = 76
const SECTION_CHROME = 8
const INPUT_ROW_HEIGHT = 24
const OUTPUT_ROW_HEIGHT = 34
const ROW_GAP = 2

function nodeRibbonColor(type: string): string {
  if (type === 'dataset' || type === 'excel' || type === 'database_input') return 'var(--chart-1)'
  if (type === 'join' || type === 'union' || type === 'lookup' || type === 'org_match') return 'var(--chart-5)'
  if (type === 'aggregate' || type === 'ratio' || type === 'formula') return 'var(--chart-3)'
  if (type === 'sql' || type === 'python') return 'var(--chart-4)'
  if (type === 'chart' || type === 'output') return 'var(--chart-6)'
  return 'var(--chart-2)'
}

function NodeTypeIcon({ icon, type }: { icon?: string | null; type?: string }) {
  return createElement(iconFor(icon, type), { size: 14, className: 'shrink-0 text-link', 'aria-hidden': true })
}

export function nodeDimensions(node: Step, spec?: Spec): { width: number; height: number } {
  const inputCount = spec
    ? spec.inputs.length
    : isSource(node)
      ? 0
      : node.type === 'join' || node.type === 'lookup'
        ? 2
        : 1
  const outputCount = spec ? spec.outputs.length : node.type === 'split' ? 2 : 1
  let height = BASE_HEADER_HEIGHT
  if (inputCount > 0) {
    height += SECTION_CHROME + inputCount * INPUT_ROW_HEIGHT + Math.max(0, inputCount - 1) * ROW_GAP
  }
  if (outputCount > 0) {
    height += SECTION_CHROME + outputCount * OUTPUT_ROW_HEIGHT + Math.max(0, outputCount - 1) * ROW_GAP
  }
  return { width: NODE_CARD_WIDTH, height }
}

export async function layout(plan: Plan, specs?: Catalogue) {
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
      return { id: n.id, ...nodeDimensions(n, spec) }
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
  onToast?: (message: string) => void
}

type ContextMenuState =
  | { kind: 'node'; nodeId: string; x: number; y: number }
  | { kind: 'edge'; edgeId: string; x: number; y: number }
  | { kind: 'pane'; x: number; y: number }

type QuickAddTarget =
  | {
      mode: 'from-port'
      sourceId: string
      sourcePort: string
      flowPoint?: Position
    }
  | {
      mode: 'insert-edge'
      edgeId: string
    }

type QuickAddState = QuickAddTarget & { x: number; y: number }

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
    data?: {
      deletable?: boolean
      onDeleteEdge?: (edgeId: string) => void
      onInsertOnEdge?: (edgeId: string, clientX: number, clientY: number) => void
    }
  }) {
    const [edgePath, labelX, labelY] = getBezierPath({
      sourceX,
      sourceY,
      sourcePosition,
      targetX,
      targetY,
      targetPosition,
    })
    const showControls = Boolean(selected && data?.deletable && (data.onDeleteEdge || data.onInsertOnEdge))
    return (
      <>
        <BaseEdge id={id} path={edgePath} style={style} />
        {(label !== undefined || showControls) && (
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
              {showControls && data?.onInsertOnEdge && (
                <Button
                  size="sm"
                  variant="secondary"
                  isIconOnly
                  className="size-5 min-w-5 rounded-full p-0 shadow-surface"
                  aria-label="在连线中点插入节点"
                  onPress={() => {
                    const rect = document.querySelector(`[data-id="${id}"]`)?.getBoundingClientRect()
                    const cx = rect ? rect.left + rect.width / 2 : window.innerWidth / 2
                    const cy = rect ? rect.top + rect.height / 2 : window.innerHeight / 2
                    data.onInsertOnEdge?.(id, cx, cy)
                  }}
                >
                  <Plus size={12} aria-hidden />
                </Button>
              )}
              {showControls && data?.onDeleteEdge && (
                <Button
                  size="sm"
                  variant="danger"
                  isIconOnly
                  className="size-5 min-w-5 rounded-full p-0"
                  aria-label="删除连线"
                  onPress={() => {
                    data.onDeleteEdge?.(id)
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
      onQuickAddFromPort?: (port: string, clientX: number, clientY: number) => void
      issues: Issue[]
      pendingSource?: { nodeId: string; port: string }
      onHandleKeyConnect: (side: 'source' | 'target', nodeId: string, port: string) => void
    }
  }) {
    const { fitView } = useReactFlow()
    const updateNodeInternals = useUpdateNodeInternals()
    const hasError = data.issues.length > 0 || data.progress?.state === 'failed'
    const isRunning = data.progress?.state === 'running'
    const ribbonColor = nodeRibbonColor(data.node.type)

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
        className={`relative flex flex-col rounded-lg border bg-surface py-1.5 shadow-surface transition-colors hover:border-accent/70 motion-reduce:transition-none ${borderClass} ${selectedClass}`}
      >
        {/* 左侧 3px 语义色带 */}
        <span
          aria-hidden="true"
          className="pointer-events-none absolute top-0 bottom-0 left-0 w-[3px] rounded-l-lg"
          style={{ background: ribbonColor }}
        />
        {data.change && (
          <span
            className={`absolute -top-3 right-2 rounded-md px-2 text-xs font-semibold ${data.change === '删除' ? 'bg-danger-soft text-danger-soft-foreground' : data.change === '新增' ? 'bg-success-soft text-success-soft-foreground' : 'bg-accent-soft text-accent-soft-foreground'}`}
          >
            {data.change}
          </span>
        )}
        <div className="flex min-w-0 flex-col gap-0.5 ps-3 pe-2.5">
          <div className="flex h-6 min-w-0 items-center justify-between gap-1">
            <Button
              size="sm"
              variant="ghost"
              onPress={() => {
                data.select()
              }}
              className="h-6 min-w-0 flex-1 justify-start gap-1 px-0 font-semibold"
            >
              <NodeTypeIcon icon={data.spec.icon} type={data.node.type} />
              <span className="min-w-0 truncate text-xs" title={data.displayName}>
                {data.displayName}
              </span>
            </Button>
            <div className="flex shrink-0 items-center gap-0.5">
              {data.insight && data.insight.node_ids[0] && (
                <span className="inline-flex" title={data.insight.text}>
                  <Button
                    size="sm"
                    variant="ghost"
                    isIconOnly
                    data-insight
                    className={`size-5 min-w-5 ${data.warning ? 'text-warning-soft-foreground' : 'text-accent'}`}
                    aria-label={`定位来源节点，${data.insight.text}`}
                    onPointerDown={(event) => {
                      event.stopPropagation()
                    }}
                    onPress={() => {
                      const targetId = data.insight?.node_ids[0]
                      if (!targetId) return
                      data.select(targetId)
                      void fitView({ nodes: [{ id: targetId }], padding: 18, maxZoom: 1 })
                    }}
                  >
                    <Sparkles size={12} aria-hidden />
                  </Button>
                </span>
              )}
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
                  {data.progress.state === 'failed' && <XCircle size={11} className="me-0.5 inline" aria-hidden />}
                  {data.progress.error_code === 'ANALYSIS_TIMEOUT' ? '超时' : stateLabels[data.progress.state]}
                </Chip>
              )}
            </div>
          </div>
          <span className="h-4 truncate text-[11px] leading-4 text-foreground/90" title={data.title}>
            {data.title}
          </span>
          <div
            className={`flex h-4 min-w-0 items-center gap-1 text-[11px] leading-4 tabular-nums ${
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
        </div>
        {data.spec.inputs.length > 0 && (
          <div className="mt-1 flex flex-col gap-0.5 border-t border-separator/70 pt-1">
            {data.spec.inputs.map((p) => {
              const error = data.issues.some((i) => i.port === p.name)
              return (
                <div key={p.name} className="relative flex h-6 items-center ps-3 pe-2.5">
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
                      width: 11,
                      height: 11,
                    }}
                    onKeyDown={(event) => {
                      if (event.key === 'Enter' || event.key === ' ') {
                        event.preventDefault()
                        event.stopPropagation()
                        data.onHandleKeyConnect('target', data.node.id, p.name)
                      }
                    }}
                  />
                  <span className={`truncate text-[11px] ${error ? 'font-medium text-danger' : 'text-muted'}`}>
                    {p.label}
                    {p.required ? ' *' : ''}
                  </span>
                </div>
              )
            })}
          </div>
        )}
        {data.spec.outputs.length > 0 && (
          <div className="mt-1 flex flex-col gap-0.5 border-t border-separator/70 pt-1">
            {data.spec.outputs.map((p) => {
              const error = data.issues.some((i) => i.port === p.name)
              const isPendingSource = data.pendingSource?.nodeId === data.node.id && data.pendingSource.port === p.name
              return (
                <div
                  key={p.name}
                  className="relative flex h-[34px] min-w-0 items-center justify-between gap-1 ps-3 pe-2.5"
                >
                  <div className="flex min-w-0 flex-1 flex-col">
                    <span
                      className={`truncate text-[11px] leading-tight ${error ? 'font-medium text-danger' : 'text-foreground'}`}
                    >
                      {p.label}
                    </span>
                    <span
                      className="truncate text-[11px] leading-tight text-muted tabular-nums"
                      title={data.portSummary[p.name] || '结构待确定'}
                    >
                      {data.portSummary[p.name] || '结构待确定'}
                    </span>
                  </div>
                  <div className="flex shrink-0 items-center gap-0.5">
                    {!data.readOnly && data.onQuickAddFromPort && (
                      <Button
                        className="size-6 min-w-6"
                        data-quick-add
                        onPointerDown={(event) => {
                          event.stopPropagation()
                        }}
                        size="sm"
                        variant="ghost"
                        isIconOnly
                        aria-label={`从${data.displayName}的${p.label}端口添加下游节点`}
                        onPress={(e) => {
                          const target = e.target instanceof HTMLElement ? e.target.getBoundingClientRect() : null
                          const cx = target ? target.right + 8 : window.innerWidth / 2
                          const cy = target ? target.top : window.innerHeight / 2
                          data.onQuickAddFromPort?.(p.name, cx, cy)
                        }}
                      >
                        <Plus size={13} aria-hidden />
                      </Button>
                    )}
                    <Button
                      className="size-6 min-w-6"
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
                      <Eye size={13} aria-hidden />
                    </Button>
                  </div>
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
                      width: 11,
                      height: 11,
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
    onToast,
  }: Props) {
    const { plan, selected } = draft
    const containerRef = useRef<HTMLDivElement>(null)
    const [moving, move] = useState<{ id: string; point: Position } | null>(null)
    const [snapToGrid, setSnapToGrid] = useState(false)
    const [miniMapOverride, setMiniMapOverride] = useState<boolean | null>(null)
    const [pendingSource, setPendingSource] = useState<{ nodeId: string; port: string }>()
    const [contextMenu, setContextMenu] = useState<ContextMenuState | null>(null)
    const [quickAdd, setQuickAdd] = useState<QuickAddState | null>(null)
    const [quickAddQuery, setQuickAddQuery] = useState('')
    const [multiSelectedIds, setMultiSelectedIds] = useState<string[]>([])
    const clipboardRef = useRef<string[]>([])
    const connectingRef = useRef<{ nodeId: string; handleId: string; handleType: 'source' | 'target' } | null>(null)
    const connectSucceededRef = useRef(false)
    const draggingRef = useRef<string | null>(null)
    const reconnecting = useRef<string | undefined>(undefined)
    const [focused, focus] = useState<string>()
    const [flow, setFlow] = useState<{
      screenToFlowPosition: (point: Position) => Position
      fitView: (opts?: { nodes?: { id: string }[]; padding?: number; maxZoom?: number }) => Promise<boolean>
    }>()
    const notify = (message: string) => {
      onToast?.(message)
      onAnnounce?.(message)
    }
    const valid = (link: Link, id?: string) => !disabled && canConnect(plan, link, { specs, datasets, schema }, id)
    const apply = (link: Link, id?: string) => {
      if (disabled) return false
      const reason = canConnectReason(plan, link, { specs, datasets, schema }, id)
      if (reason) {
        notify(`无法连线：${reason}`)
        return false
      }
      connectSucceededRef.current = true
      edit({ ...draft, selected: link.target, port: undefined, plan: connect(plan, link, id) })
      return true
    }

    const activeMultiIds = useMemo(
      () => multiSelectedIds.filter((id) => plan.nodes.some((n) => n.id === id)),
      [multiSelectedIds, plan.nodes],
    )

    const clampOverlay = (clientX: number, clientY: number, width = 236, height = 280) => {
      const rect = containerRef.current?.getBoundingClientRect()
      const rawX = rect ? clientX - rect.left : clientX
      const rawY = rect ? clientY - rect.top : clientY
      const maxX = rect ? Math.max(8, rect.width - width) : rawX
      const maxY = rect ? Math.max(8, rect.height - height) : rawY
      return {
        x: Math.max(8, Math.min(rawX, maxX)),
        y: Math.max(8, Math.min(rawY, maxY)),
      }
    }

    const openQuickAdd = (next: QuickAddTarget, clientX: number, clientY: number) => {
      if (disabled) return
      setContextMenu(null)
      setQuickAddQuery('')
      const pos = clampOverlay(clientX, clientY, 240, 280)
      setQuickAdd({ ...next, ...pos })
    }

    const deleteEdge = (edgeId: string) => {
      if (disabled || !plan.edges.some((e) => e.id === edgeId)) return
      edit({ ...draft, plan: disconnect(plan, edgeId) })
      focus(undefined)
      setContextMenu(null)
      onAnnounce?.('已删除连线')
    }

    const runCopy = (ids?: string[]) => {
      const targets = ids?.length ? ids : activeMultiIds.length > 1 ? activeMultiIds : selected ? [selected] : []
      if (!targets.length) return
      clipboardRef.current = targets
      notify(`已复制 ${formatNumber(targets.length)} 个节点，按 ${formatShortcut('⌘V')} 粘贴`)
    }

    const runPaste = (explicitIds?: string[]) => {
      if (disabled) return
      const sourceIds = explicitIds?.length ? explicitIds : clipboardRef.current
      if (!sourceIds.length) return
      const res = duplicateNodes(draft, sourceIds, { specs, datasets, schema })
      if ('error' in res) {
        notify(res.error)
        return
      }
      edit(res.draft)
      setMultiSelectedIds(res.pastedIds.length > 1 ? res.pastedIds : [])
      notify(`已粘贴 ${formatNumber(res.pastedIds.length)} 个节点`)
    }

    const runAlign = (mode: AlignMode) => {
      if (disabled || activeMultiIds.length < 2) return
      edit(alignNodes(draft, activeMultiIds, mode))
      onAnnounce?.('已对齐选中节点')
    }

    const runDistribute = (axis: 'horizontal' | 'vertical') => {
      if (disabled || activeMultiIds.length < 3) return
      edit(distributeNodes(draft, activeMultiIds, axis))
      onAnnounce?.(axis === 'horizontal' ? '已水平等距分布' : '已垂直等距分布')
    }

    const runBatchDelete = () => {
      if (disabled || activeMultiIds.length < 2) return
      const count = activeMultiIds.length
      edit(removeNodes(draft, activeMultiIds))
      setMultiSelectedIds([])
      notify(`已删除 ${formatNumber(count)} 个节点，可按 ${formatShortcut('⌘Z')} 撤销`)
    }

    useEffect(() => {
      if (!contextMenu && !quickAdd) return
      const close = () => {
        setContextMenu(null)
        setQuickAdd(null)
      }
      const onKey = (event: KeyboardEvent) => {
        if (event.key === 'Escape') {
          setContextMenu(null)
          setQuickAdd(null)
        }
      }
      window.addEventListener('pointerdown', close)
      window.addEventListener('keydown', onKey)
      return () => {
        window.removeEventListener('pointerdown', close)
        window.removeEventListener('keydown', onKey)
      }
    }, [contextMenu, quickAdd])

    const openContextMenu = (
      event: MouseEvent | React.MouseEvent,
      menu: { kind: 'node'; nodeId: string } | { kind: 'edge'; edgeId: string } | { kind: 'pane' },
    ) => {
      event.preventDefault()
      event.stopPropagation()
      setQuickAdd(null)
      const pos = clampOverlay(event.clientX, event.clientY, 196, 220)
      setContextMenu({ ...menu, ...pos })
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

      const source = node.type === 'dataset' ? datasets.find((d) => d.id === node.config.dataset_id) : undefined
      const excelColCount = node.type === 'excel' ? Object.keys(excelColumnsOf(node) ?? {}).length : 0
      const title = isDatabaseInput(node)
        ? '尚未绑定数据库外表'
        : unconfigured(node)
          ? spec.description
          : node.type === 'excel'
            ? `本地表格 · ${formatNumber(excelColCount)} 列`
            : summary(node, source?.name ?? '数据集不可用', spec)
      const size = nodeDimensions(node, spec)

      return {
        id: node.id,
        selected: selected === node.id || activeMultiIds.includes(node.id),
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
          onQuickAddFromPort: !disabled
            ? (port: string, clientX: number, clientY: number) => {
                openQuickAdd({ mode: 'from-port', sourceId: node.id, sourcePort: port }, clientX, clientY)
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

    const openQuickAddRef = useRef(openQuickAdd)
    useEffect(() => {
      openQuickAddRef.current = openQuickAdd
    })

    // 结构或自动保存状态更新不应在拖动途中替换连线锚点。
    const edges = useMemo(() => {
      const reducedMotion =
        typeof window !== 'undefined' &&
        typeof window.matchMedia === 'function' &&
        window.matchMedia('(prefers-reduced-motion: reduce)').matches
      const runningNodeIds = new Set(progress.filter((item) => item.state === 'running').map((item) => item.node_id))
      return plan.edges.map((e) => {
        const change = diff?.edges.get(e.id)
        const target = plan.nodes.find((n) => n.id === e.target)
        const multiple = target && specFor(specs, target.type).inputs.find((p) => p.name === e.target_port)?.multiple
        const sourceLabel = nodeDisplayName(plan, e.source, specs)
        const targetLabel = nodeDisplayName(plan, e.target, specs)
        const flowing = !change && runningNodeIds.has(e.target)
        return {
          ...e,
          sourceHandle: e.source_port,
          targetHandle: e.target_port,
          selected: focused === e.id,
          animated: flowing && !reducedMotion,
          ariaLabel: `从 ${sourceLabel} 连接到 ${targetLabel}`,
          label: change ?? (multiple ? formatNumber(e.ordinal + 1) : undefined),
          data: {
            deletable: !disabled,
            onDeleteEdge: (edgeId: string) => {
              edit({ ...draft, plan: disconnect(plan, edgeId) })
              focus(undefined)
              onAnnounce?.('已删除连线')
            },
            onInsertOnEdge: (edgeId: string, clientX: number, clientY: number) => {
              openQuickAddRef.current({ mode: 'insert-edge', edgeId }, clientX, clientY)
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
                : flowing || focused === e.id
                  ? 'var(--accent)'
                  : 'var(--muted)',
            strokeWidth: change || focused === e.id ? 2.5 : flowing ? 2.2 : 1.6,
          },
        }
      })
    }, [plan, specs, issues, focused, diff, disabled, draft, edit, onAnnounce, progress])

    const commitPositions = (movedNodes: ReadonlyArray<{ id: string; position: Position }>) => {
      if (!movedNodes.length) return
      const nextPositions: Record<string, unknown> = { ...(plan.positions ?? {}) }
      let changed = false
      for (const item of movedNodes) {
        const nextPos = snapToGrid
          ? { x: Math.round(item.position.x / 20) * 20, y: Math.round(item.position.y / 20) * 20 }
          : { x: Math.round(item.position.x), y: Math.round(item.position.y) }
        const prev = locate(plan, item.id)
        if (prev.x !== nextPos.x || prev.y !== nextPos.y) {
          nextPositions[item.id] = nextPos
          changed = true
        }
      }
      if (!changed) return
      const primaryId = movedNodes[0]?.id ?? draft.selected
      edit({
        ...draft,
        selected: activeMultiIds.length > 1 ? draft.selected : primaryId,
        port: primaryId === draft.selected ? draft.port : undefined,
        plan: {
          ...plan,
          positions: nextPositions,
        },
      })
    }

    const commitPosition = (id: string, point: Position) => {
      commitPositions([{ id, position: point }])
    }

    const quickAddOptions = useMemo(() => {
      if (!quickAdd) return []
      const candidates = Object.values(specs).filter((spec) => {
        if (!spec.can_add || !spec.inputs.length) return false
        if (quickAdd.mode === 'insert-edge') {
          if (!spec.outputs.length) return false
          const res = insertNodeOnEdge(draft, quickAdd.edgeId, spec, { specs, datasets, schema })
          return !('error' in res)
        }
        const upstream = structure(plan, quickAdd.sourceId, datasets, schema, specs, quickAdd.sourcePort)
        return allowed(spec, upstream, spec.inputs[0]?.name)
      })
      const needle = quickAddQuery.trim().toLowerCase()
      if (!needle) return candidates
      return candidates.filter((spec) =>
        `${spec.label} ${spec.type} ${spec.category} ${spec.description}`.toLowerCase().includes(needle),
      )
    }, [quickAdd, specs, draft, datasets, schema, plan, quickAddQuery])

    const applyQuickAdd = (spec: Spec) => {
      if (!quickAdd || disabled) return
      if (quickAdd.mode === 'insert-edge') {
        const res = insertNodeOnEdge(draft, quickAdd.edgeId, spec, { specs, datasets, schema })
        setQuickAdd(null)
        if ('error' in res) {
          notify(res.error)
          return
        }
        edit(res.draft)
        notify(`已在连线中点插入「${spec.label}」`)
        return
      }
      const sourcePos = locate(plan, quickAdd.sourceId)
      const point = quickAdd.flowPoint ?? { x: sourcePos.x + 280, y: sourcePos.y }
      const placed = placeNode({ ...draft, selected: quickAdd.sourceId, port: quickAdd.sourcePort }, spec, point)
      const firstInput = spec.inputs[0]
      let nextPlan = placed.plan
      if (firstInput) {
        const reason = canConnectReason(
          nextPlan,
          {
            source: quickAdd.sourceId,
            sourceHandle: quickAdd.sourcePort,
            target: placed.selected,
            targetHandle: firstInput.name,
          },
          { specs, datasets, schema },
        )
        if (reason) {
          setQuickAdd(null)
          notify(reason)
          return
        }
        nextPlan = connect(nextPlan, {
          source: quickAdd.sourceId,
          sourceHandle: quickAdd.sourcePort,
          target: placed.selected,
          targetHandle: firstInput.name,
        })
      }
      setQuickAdd(null)
      edit({ ...placed, plan: nextPlan })
      notify(`已添加并连接「${spec.label}」`)
    }

    const showMiniMap = miniMapOverride ?? nodes.length > 8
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
          const mod = event.metaKey || event.ctrlKey
          const keyLower = event.key.toLowerCase()
          if (mod && keyLower === 'c') {
            if (activeMultiIds.length > 0 || selected) {
              event.preventDefault()
              runCopy()
            }
            return
          }
          if (mod && keyLower === 'v') {
            if (!disabled && clipboardRef.current.length > 0) {
              event.preventDefault()
              runPaste()
            }
            return
          }
          if (event.key === 'Escape') {
            if (pendingSource) {
              setPendingSource(undefined)
              onAnnounce?.('已取消端口连线')
              return
            }
            if (quickAdd) {
              setQuickAdd(null)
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
            if (activeMultiIds.length > 0) {
              setMultiSelectedIds([])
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
            if (activeMultiIds.length > 1) {
              event.preventDefault()
              runBatchDelete()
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
            setQuickAdd(null)
            setMultiSelectedIds([])
            focus(undefined)
            setPendingSource(undefined)
            onClearSelection?.()
          }}
          onSelectionChange={({ nodes: selectedNodes }) => {
            const ids = selectedNodes.map((n) => n.id)
            if (ids.length > 1) {
              setMultiSelectedIds(ids)
            } else if (multiSelectedIds.length > 0) {
              setMultiSelectedIds([])
            }
          }}
          selectionKeyCode="Shift"
          multiSelectionKeyCode={['Shift', 'Meta', 'Control']}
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
            setQuickAdd(null)
            focus(undefined)
            if (
              event.target instanceof Element &&
              event.target.closest('[data-insight], [data-preview], [data-quick-add]')
            )
              return
            if (event.shiftKey || event.metaKey || event.ctrlKey) {
              setMultiSelectedIds((prev) => {
                const base = prev.length ? prev : selected ? [selected] : []
                return base.includes(n.id) ? base.filter((id) => id !== n.id) : [...base, n.id]
              })
              return
            }
            setMultiSelectedIds([])
            select(n.id, n.id === selected ? draft.port : undefined)
          }}
          onNodeDoubleClick={(event, n) => {
            if (
              event.target instanceof Element &&
              event.target.closest('[data-insight], [data-preview], [data-quick-add], .react-flow__handle')
            )
              return
            configure(n.data.node)
          }}
          onNodeDragStart={(_, n) => {
            setContextMenu(null)
            setQuickAdd(null)
            draggingRef.current = n.id
          }}
          onNodeDrag={(_, n) => {
            move({ id: n.id, point: n.position })
          }}
          onNodeDragStop={(_, n, draggedNodes) => {
            draggingRef.current = null
            move(null)
            if (Array.isArray(draggedNodes) && draggedNodes.length > 1) {
              commitPositions(draggedNodes.map((item) => ({ id: item.id, position: item.position })))
            } else {
              commitPosition(n.id, n.position)
            }
          }}
          isValidConnection={(e) => valid(e, reconnecting.current)}
          onConnectStart={(_, params) => {
            connectSucceededRef.current = false
            if (
              params.nodeId &&
              params.handleId &&
              (params.handleType === 'source' || params.handleType === 'target')
            ) {
              connectingRef.current = {
                nodeId: params.nodeId,
                handleId: params.handleId,
                handleType: params.handleType,
              }
            }
          }}
          onConnect={(e) => {
            apply(e)
          }}
          onConnectEnd={(event) => {
            const started = connectingRef.current
            connectingRef.current = null
            if (connectSucceededRef.current || !started || disabled) return
            const targetEl = event.target instanceof Element ? event.target : null
            // 若拖线松手在目标节点句柄上但未接通，提示中文非法连线原因
            const handleEl = targetEl?.closest('.react-flow__handle')
            const nodeEl = targetEl?.closest('.react-flow__node')
            if (handleEl && nodeEl) {
              const targetNodeId = nodeEl.getAttribute('data-id')
              const targetHandleId = handleEl.getAttribute('data-handleid')
              if (targetNodeId && targetHandleId) {
                const link: Link =
                  started.handleType === 'source'
                    ? {
                        source: started.nodeId,
                        sourceHandle: started.handleId,
                        target: targetNodeId,
                        targetHandle: targetHandleId,
                      }
                    : {
                        source: targetNodeId,
                        sourceHandle: targetHandleId,
                        target: started.nodeId,
                        targetHandle: started.handleId,
                      }
                const reason = canConnectReason(plan, link, { specs, datasets, schema }, reconnecting.current)
                if (reason) notify(`无法连线：${reason}`)
              }
              return
            }
            // 从输出端口拖线至空白画布松手：弹出兼容节点快速添加面板
            if (started.handleType === 'source' && flow && targetEl?.closest('.react-flow__pane')) {
              const point = 'clientX' in event ? { x: event.clientX, y: event.clientY } : null
              if (point) {
                const flowPoint = flow.screenToFlowPosition(point)
                openQuickAdd(
                  { mode: 'from-port', sourceId: started.nodeId, sourcePort: started.handleId, flowPoint },
                  point.x,
                  point.y,
                )
              }
            }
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
              setMiniMapOverride((prev) => !(prev ?? nodes.length > 8))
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

        {!diff && activeMultiIds.length > 1 ? (
          <div className="pointer-events-none absolute inset-x-0 top-2 z-20 flex justify-center px-3">
            <div
              ref={stopFlowEvents}
              role="toolbar"
              aria-label="多选节点快捷操作"
              onPointerDown={(e) => {
                e.stopPropagation()
              }}
              onMouseDown={(e) => {
                e.stopPropagation()
              }}
              className="pointer-events-auto flex max-w-full items-center gap-0.5 overflow-x-auto rounded-md border border-separator bg-overlay/95 px-1.5 py-0.5 shadow-overlay backdrop-blur-xs"
            >
              <span className="px-1.5 text-xs font-medium text-foreground tabular-nums">
                已选 {formatNumber(activeMultiIds.length)} 个节点
              </span>
              {!disabled && (
                <>
                  <span className="mx-0.5 h-3.5 w-px shrink-0 bg-separator" aria-hidden />
                  <Button
                    size="sm"
                    variant="ghost"
                    isIconOnly
                    className="size-6 min-w-6"
                    aria-label="左对齐"
                    onPress={() => {
                      runAlign('left')
                    }}
                  >
                    <AlignStartVertical size={13} aria-hidden />
                  </Button>
                  <Button
                    size="sm"
                    variant="ghost"
                    isIconOnly
                    className="size-6 min-w-6"
                    aria-label="水平居中对齐"
                    onPress={() => {
                      runAlign('center')
                    }}
                  >
                    <AlignCenterVertical size={13} aria-hidden />
                  </Button>
                  <Button
                    size="sm"
                    variant="ghost"
                    isIconOnly
                    className="size-6 min-w-6"
                    aria-label="右对齐"
                    onPress={() => {
                      runAlign('right')
                    }}
                  >
                    <AlignEndVertical size={13} aria-hidden />
                  </Button>
                  <Button
                    size="sm"
                    variant="ghost"
                    isIconOnly
                    className="size-6 min-w-6"
                    aria-label="顶对齐"
                    onPress={() => {
                      runAlign('top')
                    }}
                  >
                    <AlignStartHorizontal size={13} aria-hidden />
                  </Button>
                  <Button
                    size="sm"
                    variant="ghost"
                    isIconOnly
                    className="size-6 min-w-6"
                    aria-label="垂直居中对齐"
                    onPress={() => {
                      runAlign('middle')
                    }}
                  >
                    <AlignCenterHorizontal size={13} aria-hidden />
                  </Button>
                  <Button
                    size="sm"
                    variant="ghost"
                    isIconOnly
                    className="size-6 min-w-6"
                    aria-label="底对齐"
                    onPress={() => {
                      runAlign('bottom')
                    }}
                  >
                    <AlignEndHorizontal size={13} aria-hidden />
                  </Button>
                  {activeMultiIds.length >= 3 && (
                    <>
                      <span className="mx-0.5 h-3.5 w-px shrink-0 bg-separator" aria-hidden />
                      <Button
                        size="sm"
                        variant="ghost"
                        isIconOnly
                        className="size-6 min-w-6"
                        aria-label="水平等距分布"
                        onPress={() => {
                          runDistribute('horizontal')
                        }}
                      >
                        <AlignHorizontalSpaceAround size={13} aria-hidden />
                      </Button>
                      <Button
                        size="sm"
                        variant="ghost"
                        isIconOnly
                        className="size-6 min-w-6"
                        aria-label="垂直等距分布"
                        onPress={() => {
                          runDistribute('vertical')
                        }}
                      >
                        <AlignVerticalSpaceAround size={13} aria-hidden />
                      </Button>
                    </>
                  )}
                  <span className="mx-0.5 h-3.5 w-px shrink-0 bg-separator" aria-hidden />
                  <Button
                    size="sm"
                    variant="ghost"
                    className="h-6 gap-1 px-1.5 text-xs"
                    aria-label="复制选中节点"
                    onPress={() => {
                      runPaste(activeMultiIds)
                    }}
                  >
                    <Copy size={12} aria-hidden />
                    <span>复制</span>
                  </Button>
                  <Button
                    size="sm"
                    variant="ghost"
                    className="h-6 gap-1 px-1.5 text-xs text-danger"
                    aria-label="批量删除节点"
                    onPress={runBatchDelete}
                  >
                    <Trash2 size={12} aria-hidden />
                    <span>删除</span>
                  </Button>
                </>
              )}
            </div>
          </div>
        ) : (
          activeNode &&
          activeNodeSpec && (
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
          )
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
                {!disabled && (
                  <button
                    type="button"
                    role="menuitem"
                    className="flex w-full items-center gap-2 rounded-sm px-2 py-1.5 text-start text-foreground hover:bg-surface-secondary"
                    onClick={() => {
                      setContextMenu(null)
                      runPaste([menuNode.id])
                    }}
                  >
                    <Copy size={13} className="shrink-0 text-muted" aria-hidden />
                    <span className="flex-1">创建副本</span>
                    <span className="text-[11px] text-muted">{formatShortcut('⌘C/V')}</span>
                  </button>
                )}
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
              <>
                <button
                  type="button"
                  role="menuitem"
                  disabled={disabled}
                  className="flex w-full items-center gap-2 rounded-sm px-2 py-1.5 text-start text-foreground hover:bg-surface-secondary disabled:cursor-not-allowed disabled:opacity-45"
                  onClick={(e) => {
                    const edgeId = contextMenu.edgeId
                    setContextMenu(null)
                    openQuickAdd({ mode: 'insert-edge', edgeId }, e.clientX, e.clientY)
                  }}
                >
                  <Plus size={13} className="shrink-0 text-muted" aria-hidden />
                  <span className="flex-1">在连线中点插入节点…</span>
                </button>
                <div role="separator" className="my-1 h-px bg-separator" />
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
              </>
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

        {quickAdd && (
          <div
            ref={stopFlowEvents}
            role="dialog"
            aria-label={quickAdd.mode === 'insert-edge' ? '选择插入节点' : '选择下游节点'}
            style={{ left: quickAdd.x, top: quickAdd.y }}
            onPointerDown={(event) => {
              event.stopPropagation()
            }}
            onMouseDown={(event) => {
              event.stopPropagation()
            }}
            className="absolute z-30 flex max-h-72 w-60 flex-col overflow-hidden rounded-lg border border-separator bg-overlay shadow-overlay"
          >
            <div className="border-b border-separator p-1.5">
              <InputGroup className="h-7">
                <InputGroup.Prefix className="border-e-0 pe-1 text-muted">
                  <Search size={13} aria-hidden />
                </InputGroup.Prefix>
                <InputGroup.Input
                  autoFocus
                  aria-label="筛选兼容节点"
                  placeholder={quickAdd.mode === 'insert-edge' ? '搜索要插入的节点…' : '搜索兼容的下游节点…'}
                  className="min-w-0 flex-1 text-xs"
                  value={quickAddQuery}
                  onChange={(e) => {
                    setQuickAddQuery(e.target.value)
                  }}
                />
              </InputGroup>
            </div>
            <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain p-1">
              {quickAddOptions.length === 0 ? (
                <p className="px-2 py-4 text-center text-xs text-muted">当前上游口径暂无兼容节点</p>
              ) : (
                quickAddOptions.map((spec) => (
                  <button
                    key={spec.type}
                    type="button"
                    onClick={() => {
                      applyQuickAdd(spec)
                    }}
                    className="flex w-full items-center gap-2 rounded-sm px-2 py-1.5 text-start text-xs text-foreground hover:bg-surface-secondary"
                  >
                    <NodeTypeIcon icon={spec.icon} type={spec.type} />
                    <div className="min-w-0 flex-1">
                      <div className="truncate font-medium">{spec.label}</div>
                      <div className="truncate text-[11px] text-muted">{spec.description}</div>
                    </div>
                  </button>
                ))
              )}
            </div>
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
