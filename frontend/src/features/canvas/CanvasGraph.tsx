import { Button, Chip } from '@heroui/react'
import { stateLabels } from './run'
import {
  AlertCircle,
  AlertTriangle,
  CheckCircle2,
  Clock,
  Eye,
  Grid2x2,
  Loader2,
  Scan,
  SkipForward,
  XCircle,
  ZoomIn,
  ZoomOut,
} from 'lucide-react'
import { createElement, lazy, Suspense, useEffect, useState, useRef, useMemo } from 'react'
import { formatNumber } from '@/lib/format'
import type { CanvasItem, DatasetItem, NodeStatus, Plan, Position, Sentence } from '@/api/generated/model'
import {
  canConnect,
  isDatabaseInput,
  isSource,
  locate,
  needsConfirmation,
  nodeDisplayName,
  unconfigured,
  protection,
  rowSummary,
  address,
  connect,
  disconnect,
  type Issue,
  type Link,
  type Draft,
  type Results,
  type Step,
} from './model'

import { InsightButton } from './InsightButton'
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
  preview?: (id: string, port: string) => void
  edit: (draft: Draft) => void
  configure: (step: Step) => void
  datasets: DatasetItem[]
  schema: Results
  issues: Issue[]
  drop: (spec: Spec, point: Position) => void
  specs: Catalogue
  onAnnounce?: (message: string) => void
}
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
  const [
    {
      ReactFlow,
      Handle,
      Position,
      Background,
      useReactFlow,
      useReactFlowStoreApi,
      useUpdateNodeInternals,
      useViewportStore,
      MiniMap,
    },
  ] = await Promise.all([import('@xyflow/react'), import('@xyflow/react/base.css')])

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
      select: (id?: string) => void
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
  function Navigation({
    fitRequest,
    revealRequest,
    snapToGrid,
    onToggleSnap,
  }: Pick<Props, 'fitRequest' | 'revealRequest'> & { snapToGrid: boolean; onToggleSnap: () => void }) {
    const { fitView, getNodesBounds, zoomIn, zoomOut } = useReactFlow()
    const { viewportStore } = useReactFlowStoreApi()
    const lastReveal = useRef(revealRequest)
    const width = useViewportStore((state) => state.width)
    // 调节底部面板、选中节点或移动节点时不重置缩放与平移。
    useEffect(() => {
      const frame = requestAnimationFrame(() => {
        if (width) void fitView({ padding: 18, maxZoom: 1 })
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
            width,
            height,
            transform: [x, y, zoom],
          } = viewportStore.getState()
          const bounds = getNodesBounds([revealRequest.id])
          if (!bounds.width || !bounds.height) return
          const left = x + bounds.x * zoom
          const top = y + bounds.y * zoom
          if (left >= 0 && top >= 0 && left + bounds.width * zoom <= width && top + bounds.height * zoom <= height)
            return
          void fitView({ nodes: [revealRequest], padding: 18, maxZoom: zoom })
        })
      })
      return () => {
        cancelAnimationFrame(frame)
      }
    }, [fitView, getNodesBounds, revealRequest, viewportStore])
    return (
      <div className="absolute bottom-2 left-2 z-10 flex gap-1 rounded-md border border-separator bg-surface p-1 shadow-surface">
        <Button size="sm" variant="ghost" isIconOnly aria-label="放大" onPress={() => void zoomIn()}>
          <ZoomIn size={15} aria-hidden />
        </Button>
        <Button size="sm" variant="ghost" isIconOnly aria-label="缩小" onPress={() => void zoomOut()}>
          <ZoomOut size={15} aria-hidden />
        </Button>
        <Button
          size="sm"
          variant="ghost"
          isIconOnly
          aria-label="适应画布"
          onPress={() => void fitView({ padding: 18, maxZoom: 1 })}
        >
          <Scan size={15} aria-hidden />
        </Button>
        <Button
          size="sm"
          variant={snapToGrid ? 'secondary' : 'ghost'}
          isIconOnly
          aria-label="对齐网格"
          aria-pressed={snapToGrid}
          onPress={onToggleSnap}
        >
          <Grid2x2 size={15} aria-hidden />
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
    preview,
    edit,
    disabled,
    configure,
    datasets,
    schema,
    issues,
    drop,
    onAnnounce,
  }: Props) {
    const { plan, selected } = draft
    const [moving, move] = useState<{ id: string; point: Position } | null>(null)
    const [snapToGrid, setSnapToGrid] = useState(false)
    const [pendingSource, setPendingSource] = useState<{ nodeId: string; port: string }>()
    const draggingRef = useRef<string | null>(null)
    const reconnecting = useRef<string | undefined>(undefined)
    const [focused, focus] = useState<string>()
    const [flow, setFlow] = useState<{ screenToFlowPosition: (point: Position) => Position }>()
    const valid = (link: Link, id?: string) => !disabled && canConnect(plan, link, { specs, datasets, schema }, id)
    const apply = (link: Link, id?: string) => {
      if (!valid(link, id)) return false
      edit({ ...draft, selected: link.target, port: undefined, plan: connect(plan, link, id) })
      return true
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
          insight,
          pendingSource,
          onHandleKeyConnect: handleKeyConnect,
          select: (id = node.id) => {
            select(id)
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
            labelStyle: { fill: 'var(--foreground)' },
            labelBgStyle: { fill: 'var(--surface)' },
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
      [plan, specs, issues, focused, diff],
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

    return (
      <div
        className="relative h-full w-full min-w-0"
        onKeyDown={(event) => {
          if (event.key === 'Escape' && pendingSource) {
            setPendingSource(undefined)
            onAnnounce?.('已取消端口连线')
            return
          }
          if ((event.key === 'Delete' || event.key === 'Backspace') && focused && !disabled) {
            if (plan.edges.some((e) => e.id === focused)) {
              event.preventDefault()
              edit({ ...draft, plan: disconnect(plan, focused) })
              focus(undefined)
              onAnnounce?.('已删除连线')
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
            focus(edge.id)
          }}
          onPaneClick={() => {
            focus(undefined)
            setPendingSource(undefined)
          }}
          edgesReconnectable={!disabled}
          nodeTypes={nodeTypes}
          nodesDraggable={!disabled}
          nodesConnectable={!disabled}
          snapToGrid={snapToGrid}
          snapGrid={[20, 20]}
          deleteKeyCode={null}
          edgesFocusable
          nodesFocusable
          ariaLabelConfig={{
            'node.a11yDescription.default': '按回车选中节点，按方向键移动节点，按 Shift 加方向键大步移动，双击打开配置',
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
            onToggleSnap={() => {
              setSnapToGrid((prev) => {
                onAnnounce?.(!prev ? '已开启网格对齐' : '已关闭网格对齐')
                return !prev
              })
            }}
          />
          {focused && !disabled && plan.edges.some((e) => e.id === focused) && (
            <div className="absolute top-2 left-2 z-10">
              <Button
                size="sm"
                variant="danger-soft"
                onPress={() => {
                  edit({ ...draft, plan: disconnect(plan, focused) })
                  focus(undefined)
                  onAnnounce?.('已删除连线')
                }}
              >
                删除连线
              </Button>
            </div>
          )}
          {nodes.length > 4 && (
            <MiniMap
              pannable
              zoomable
              className="rounded-md border border-separator shadow-surface"
              style={{ width: 132, height: 84, background: 'var(--surface)' }}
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
