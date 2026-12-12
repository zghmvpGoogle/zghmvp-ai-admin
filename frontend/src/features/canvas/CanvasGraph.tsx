import { Button } from '@heroui/react'
import {
  Database,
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
import { lazy, Suspense, useEffect, useState } from 'react'
import type { CanvasItem, Plan, Position } from '@/api/generated/model'
import {
  canConnect,
  locate,
  needsConfirmation,
  protection,
  reconnect,
  type Draft,
  type Results,
  type Step,
} from './model'

import { specFor, type Catalogue, type Spec } from './schema'

export const icons = {
  database: Database,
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
    children: plan.nodes.map((n) => ({ id: n.id, width: 220, height: 96 })),
    edges: plan.edges.map((e) => ({ id: `edge-${e.target}`, sources: [e.source], targets: [e.target] })),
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
  fitRequest: number
  draft: Draft
  saved?: CanvasItem
  results: Results
  disabled: boolean
  select: (id: string) => void
  edit: (draft: Draft) => void
  configure: (step: Step) => void
  dataset: string
  specs: Catalogue
}
function summary(n: Step, name: string, spec: Spec) {
  if ('dataset_id' in n) return name
  if ('measures' in n) return n.groups?.join(' × ') || '全部汇总'
  if ('numerator' in n) return `${n.numerator} ÷ ${n.denominator}`
  if ('descending' in n) return `${n.column} · ${n.descending ? '降序' : '升序'}`
  if ('columns' in n) return Object.keys(n.columns).join('、')
  if ('parameter' in n) return n.column + ' · ' + (n.parameter ?? String(n.value))
  if ('code_source' in n) return n.code_source === 'user' ? '自主编写' : 'AI 起草'
  return spec.description
}
const Flow = lazy(async () => {
  const [{ ReactFlow, Handle, Position, Background, useReactFlow, useViewportStore, MiniMap }] = await Promise.all([
    import('@xyflow/react'),
    import('@xyflow/react/base.css'),
  ])
  function Card({
    data,
  }: {
    data: { spec: Spec; title: string; status: string; warning: boolean; active: boolean; select: () => void }
  }) {
    const Icon = icons[data.spec.icon]
    return (
      <div
        className={`flex h-24 w-[220px] flex-col gap-1 rounded-lg border bg-surface px-3 py-2 shadow-surface ${data.active ? 'border-accent ring-2 ring-accent/15' : 'border-border'}`}
      >
        {data.spec.privacy !== 'source' && (
          <Handle
            type="target"
            position={Position.Left}
            style={{ background: 'var(--border)', width: 10, height: 10 }}
          />
        )}
        <Button size="sm" variant="ghost" onPress={data.select} className="justify-start gap-2 px-0 font-semibold">
          <Icon size={16} className="text-link" />
          {data.spec.label}
        </Button>
        <span className="truncate text-xs" title={data.title}>
          {data.title}
        </span>
        <span
          className={`truncate text-xs tabular-nums ${data.warning ? 'text-warning-soft-foreground' : 'text-muted'}`}
          title={data.status}
        >
          {data.status}
        </span>
        <Handle
          type="source"
          position={Position.Right}
          style={{ background: 'var(--accent)', width: 10, height: 10 }}
        />
      </div>
    )
  }
  const nodeTypes = { step: Card }
  function Navigation({ fitRequest }: { fitRequest: number }) {
    const { fitView, zoomIn, zoomOut } = useReactFlow()
    const width = useViewportStore((state) => state.width)
    const height = useViewportStore((state) => state.height)
    useEffect(() => {
      const frame = requestAnimationFrame(() => {
        if (width && height) void fitView({ padding: 18, maxZoom: 1 })
      })
      return () => {
        cancelAnimationFrame(frame)
      }
    }, [fitView, fitRequest, width, height])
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
  function Graph({ specs, draft, fitRequest, saved, results, select, edit, disabled, configure, dataset }: Props) {
    const { plan, selected } = draft
    const [moving, move] = useState<{ id: string; point: Position } | null>(null)
    const nodes = plan.nodes.map((node) => {
      const result = results[node.id],
        pending = needsConfirmation(node, saved)
      const status = pending
        ? 'Python 待确认'
        : result?.suppressed
          ? protection(result)
          : result?.schema_only
            ? '仅列结构'
            : result
              ? '已运行'
              : '待运行'
      const spec = specFor(specs, node.type)
      const title = summary(node, dataset, spec)
      return {
        id: node.id,
        ariaLabel: `${spec.label}，${title}，${status}`,
        type: 'step',
        position: moving?.id === node.id ? moving.point : locate(plan, node.id),
        width: 220,
        height: 96,
        data: {
          node,
          spec,
          title,
          status,
          warning: pending || result?.suppressed,
          active: selected === node.id,
          select: () => {
            select(node.id)
          },
        },
      }
    })
    return (
      <ReactFlow
        nodes={nodes}
        edges={plan.edges.map((e) => ({ ...e, id: e.target, style: { stroke: 'var(--muted)', strokeWidth: 1.6 } }))}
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
        onNodeClick={(_, n) => {
          select(n.id)
        }}
        onNodeDoubleClick={(_, n) => {
          if (!disabled) configure(n.data.node)
        }}
        onNodeDrag={(_, n) => {
          move({ id: n.id, point: n.position })
        }}
        onNodeDragStop={(_, n) => {
          move(null)
          edit({
            ...draft,
            selected: n.id,
            plan: {
              ...plan,
              positions: { ...plan.positions, [n.id]: { x: Math.round(n.position.x), y: Math.round(n.position.y) } },
            },
          })
        }}
        isValidConnection={(e) => canConnect(plan, e.source, e.target)}
        onConnect={(e) => {
          edit({ ...draft, selected: e.target, plan: reconnect(plan, e.source, e.target) })
        }}
      >
        <Background color="var(--border)" gap={20} size={1} />
        <Navigation fitRequest={fitRequest} />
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
