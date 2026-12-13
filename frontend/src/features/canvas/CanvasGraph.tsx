import { Button, Chip } from '@heroui/react'
import { stateLabels } from './run'
import {
  Eye,
  Database,
  Split,
  Merge,
  Rows3,
  Search,
  ListFilter,
  Sigma,
  Divide,
  Columns3,
  ArrowDownWideNarrow,
  ChartColumn,
  CodeXml,
  Braces,
  Scan,
  ZoomIn,
  ZoomOut,
} from 'lucide-react'
import { lazy, Suspense, useEffect, useState, useRef, useMemo } from 'react'
import { formatNumber } from '@/lib/format'
import type { CanvasItem, DatasetItem, NodeStatus, Plan, Position, Sentence } from '@/api/generated/model'
import {
  canConnect,
  isSource,
  locate,
  needsConfirmation,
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
import { specFor, type Catalogue, type Spec } from './schema'

const cardSize = { width: 220, height: 156 }
const tallCardSize = { width: 220, height: 200 }
function sizeOf(node: Step) {
  return node.type === 'split' || node.type === 'join' || node.type === 'lookup' ? tallCardSize : cardSize
}

export const icons = {
  database: Database,
  split: Split,
  join: Merge,
  union: Rows3,
  lookup: Search,
  funnel: ListFilter,
  sigma: Sigma,
  divide: Divide,
  columns: Columns3,
  order: ArrowDownWideNarrow,
  chart: ChartColumn,
  query: CodeXml,
  braces: Braces,
}
export async function layout(plan: Plan) {
  const { default: ELK } = await import('elkjs/lib/elk.bundled.js')
  const result = await new ELK().layout({
    id: 'canvas',
    layoutOptions: {
      'elk.algorithm': 'layered',
      'elk.direction': 'RIGHT',
      'elk.layered.spacing.nodeNodeBetweenLayers': '56',
      'elk.spacing.nodeNode': '36',
    },
    children: plan.nodes.map((n) => ({ id: n.id, ...sizeOf(n) })),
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
}
function summary(n: Step, name: string, spec: Spec) {
  if (spec.privacy === 'source') return name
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
        return value && typeof value === 'object' ? [Object.keys(value).join('、')] : []
      case 'display':
        return typeof value === 'string' ? [field['x-labels']?.[value] ?? ''] : []
      default:
        return []
    }
  })
  return values.join(' · ') || spec.description
}
const Flow = lazy(async () => {
  const [{ ReactFlow, Handle, Position, Background, useReactFlow, useReactFlowStoreApi, useViewportStore, MiniMap }] =
    await Promise.all([import('@xyflow/react'), import('@xyflow/react/base.css')])
  function Card({
    data,
  }: {
    data: {
      spec: Spec
      node: Step
      change?: string
      title: string
      status: string
      progress?: NodeStatus
      warning: boolean
      active: boolean
      select: (id?: string) => void
      insight?: Sentence | null
      columns: Record<string, string>
      preview?: (port: string) => void
      issues: Issue[]
    }
  }) {
    const { fitView } = useReactFlow()
    const Icon = icons[data.spec.icon]
    function ports(side: 'source' | 'target') {
      const output = side === 'source'
      const list = output ? data.spec.outputs : data.spec.inputs
      return list.map((p, index) => {
        const top = 118 + index * 44 + (output && data.spec.inputs.length > 1 ? 44 : 0)
        const error = data.issues.some((i) => i.port === p.name)
        return (
          <div key={p.name}>
            <span
              style={{ top: top - 8 }}
              className={`absolute text-xs ${output ? 'right-3' : 'left-3'} ${error ? 'font-medium text-danger' : 'text-muted'}`}
            >
              {p.label}
              {p.required ? ' *' : ''}
            </span>
            {output && (
              <div className="absolute inset-x-2 flex items-center gap-1" style={{ top: top + 8 }}>
                <span className="min-w-0 flex-1 truncate font-mono text-xs text-muted" title={data.columns[p.name]}>
                  {data.columns[p.name] || '结构待确定'}
                </span>
                <Button
                  className="shrink-0"
                  data-preview
                  onPointerDown={(event) => {
                    event.stopPropagation()
                  }}
                  size="sm"
                  variant="ghost"
                  isIconOnly
                  aria-label={`预览${data.spec.label}的${p.label}端口`}
                  isDisabled={!data.preview}
                  onPress={() => data.preview?.(p.name)}
                >
                  <Eye size={14} />
                </Button>
              </div>
            )}
            <Handle
              id={p.name}
              type={side}
              position={output ? Position.Right : Position.Left}
              aria-label={`${data.spec.label} · ${p.label}`}
              style={{
                top,
                background: error ? 'var(--danger)' : output ? 'var(--accent)' : 'var(--muted)',
                width: 12,
                height: 12,
              }}
            />
          </div>
        )
      })
    }
    return (
      <div
        style={sizeOf(data.node)}
        className={`relative flex w-[220px] flex-col gap-0.5 rounded-lg border bg-surface px-3 py-2 shadow-surface ${data.issues.length ? 'border-danger' : data.active ? 'border-accent ring-2 ring-accent/15' : 'border-border'}`}
      >
        {data.change && (
          <span
            className={`absolute -top-3 right-2 rounded-md px-2 text-xs font-semibold ${data.change === '删除' ? 'bg-danger-soft text-danger-soft-foreground' : data.change === '新增' ? 'bg-success-soft text-success-soft-foreground' : 'bg-accent-soft text-accent-soft-foreground'}`}
          >
            {data.change}
          </span>
        )}
        {ports('target')}
        <div className="flex items-center justify-between gap-1">
          <Button
            size="sm"
            variant="ghost"
            onPress={() => {
              data.select()
            }}
            className="justify-start gap-2 px-0 font-semibold"
          >
            <Icon size={16} className="text-link" />
            {data.spec.label}
          </Button>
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
              {data.progress.error_code === 'ANALYSIS_TIMEOUT' ? '超时' : stateLabels[data.progress.state]}
            </Chip>
          )}
        </div>
        <span className="truncate text-xs" title={data.title}>
          {data.title}
        </span>
        <span
          className={`truncate text-xs tabular-nums ${data.warning ? 'text-warning-soft-foreground' : 'text-muted'}`}
          title={data.status}
        >
          {data.status}
        </span>
        {data.insight && (
          <InsightButton
            insight={data.insight}
            warning={data.warning}
            jump={(id) => {
              data.select(id)
              void fitView({ nodes: [{ id }], padding: 18, maxZoom: 1 })
            }}
          />
        )}
        {ports('source')}
      </div>
    )
  }
  const nodeTypes = { step: Card }
  function Navigation({ fitRequest, revealRequest }: Pick<Props, 'fitRequest' | 'revealRequest'>) {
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
    // 仅响应手动展开。等节点库占位和 React Flow 的尺寸观察器更新后再核对选中节点。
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
      <div className="absolute bottom-2 left-2 z-10 flex gap-1 rounded-md border border-separator bg-surface p-1">
        <Button size="sm" variant="ghost" isIconOnly aria-label="放大" onPress={() => void zoomIn()}>
          <ZoomIn size={15} />
        </Button>
        <Button size="sm" variant="ghost" isIconOnly aria-label="缩小" onPress={() => void zoomOut()}>
          <ZoomOut size={15} />
        </Button>
        <Button
          size="sm"
          variant="ghost"
          isIconOnly
          aria-label="适应画布"
          onPress={() => void fitView({ padding: 18, maxZoom: 1 })}
        >
          <Scan size={15} />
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
  }: Props) {
    const { plan, selected } = draft
    const [moving, move] = useState<{ id: string; point: Position } | null>(null)
    const reconnecting = useRef<string | undefined>(undefined)
    const [focused, focus] = useState<string>()
    const [flow, setFlow] = useState<{ screenToFlowPosition: (point: Position) => Position }>()
    const valid = (link: Link, id?: string) => !disabled && canConnect(plan, link, { specs, datasets, schema }, id)
    const apply = (link: Link, id?: string) => {
      if (!valid(link, id)) return
      edit({ ...draft, selected: link.target, port: undefined, plan: connect(plan, link, id) })
    }
    const nodes = plan.nodes.map((node) => {
      const spec = specFor(specs, node.type)
      const problems = issues.filter(
        (i) => i.node_id === node.id || (i.code === 'unknown_output' && i.source_node_id === node.id),
      )
      const result = results[address(node.id, selected === node.id && draft.port ? draft.port : spec.primary)],
        pending = needsConfirmation(node, saved) || (node.type === 'sql' && sqlPending?.includes(node.id))
      const run = progress.find((n) => n.node_id === node.id)
      const insight =
        !pending && !problems.length && !result?.schema_only && !result?.suppressed ? result?.insight : null
      const status = problems.some((i) => i.code === 'required_input' || i.code === 'union_inputs')
        ? '待连线 · 请连接输入端口'
        : unconfigured(node)
          ? '待配置 · 双击配置'
          : problems.some((i) => i.code === 'pending_upstream')
            ? '上游待配置'
            : problems.length
              ? '请检查端口或配置'
              : pending
                ? node.type === 'sql' || (node.type === 'python' && node.config.code_source === 'ai_draft')
                  ? 'AI 起草·待确认'
                  : 'Python 待确认'
                : stale?.has(node.id)
                  ? '结果已过期 · 请重新运行'
                  : result?.suppressed && !insight
                    ? protection(result)
                    : result?.schema_only
                      ? '仅列结构'
                      : run
                        ? run.state === 'queued' || run.state === 'skipped'
                          ? ''
                          : `耗时 ${formatNumber(run.duration_ms)} 毫秒`
                        : result
                          ? '已运行'
                          : '待运行'
      const source = isSource(node) ? datasets.find((d) => d.id === node.config.dataset_id) : undefined
      const title = unconfigured(node) ? spec.description : summary(node, source?.name ?? '数据集不可用', spec)
      const size = sizeOf(node)
      return {
        id: node.id,
        className: diff?.nodes.has(node.id)
          ? `rounded-lg ring-2 ${diff.nodes.get(node.id) === '新增' ? 'ring-success' : diff.nodes.get(node.id) === '删除' ? 'ring-danger' : 'ring-accent'}`
          : undefined,
        ariaLabel: [diff?.nodes.get(node.id), spec.label, title, status, run && stateLabels[run.state], insight?.text]
          .filter(Boolean)
          .join('，'),
        type: 'step',
        position: moving?.id === node.id ? moving.point : locate(plan, node.id),
        ...size,
        // 卡片尺寸固定，更新洞察或选中项时保留 React Flow 已测量的端口位置。
        measured: size,
        data: {
          change: diff?.nodes.get(node.id),
          columns: Object.fromEntries(
            spec.outputs.map((p) => {
              const key = address(node.id, p.name)
              const output = results[key]
              const columns = Object.entries(schema[key]?.columns ?? {})
                .map(([name, type]) => `${name} · ${type}`)
                .join('、')
              return [p.name, output?.suppressed ? '受保护' : (output && rowSummary(output)) || columns]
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
          progress: run,
          issues: problems,
          warning: !!(pending || result?.suppressed || problems.length),
          active: selected === node.id,
          insight,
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
          return {
            ...e,
            sourceHandle: e.source_port,
            targetHandle: e.target_port,
            selected: focused === e.id,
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
    return (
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
        onEdgeClick={(_, edge) => {
          focus(edge.id)
        }}
        onPaneClick={() => {
          focus(undefined)
        }}
        edgesReconnectable={!disabled}
        nodeTypes={nodeTypes}
        nodesDraggable={!disabled}
        nodesConnectable={!disabled}
        deleteKeyCode={null}
        edgesFocusable={false}
        nodesFocusable={false}
        ariaLabelConfig={{ 'handle.ariaLabel': '节点连接端口', 'minimap.ariaLabel': '画布缩略图' }}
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
        onNodeDrag={(_, n) => {
          move({ id: n.id, point: n.position })
        }}
        onNodeDragStop={(_, n) => {
          move(null)
          edit({
            ...draft,
            selected: n.id,
            port: n.id === draft.selected ? draft.port : undefined,
            plan: {
              ...plan,
              positions: { ...plan.positions, [n.id]: { x: Math.round(n.position.x), y: Math.round(n.position.y) } },
            },
          })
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
        <Navigation fitRequest={fitRequest} revealRequest={revealRequest} />
        {focused && !disabled && plan.edges.some((e) => e.id === focused) && (
          <div className="absolute top-2 left-2 z-10">
            <Button
              size="sm"
              variant="danger-soft"
              onPress={() => {
                edit({ ...draft, plan: disconnect(plan, focused) })
                focus(undefined)
              }}
            >
              删除连线
            </Button>
          </div>
        )}
        {nodes.length > 4 && (
          <MiniMap
            style={{ width: 100, height: 64, background: 'var(--surface)' }}
            nodeColor="var(--accent)"
            maskColor="var(--separator)"
            ariaLabel="画布缩略图"
          />
        )}
      </ReactFlow>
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
