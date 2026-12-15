import type { Plan } from '@/api/generated/model'

const NODE_W = 28
const NODE_H = 12

function nodeToneColor(type: string): string {
  if (type === 'dataset' || type === 'excel' || type === 'database_input') return 'var(--chart-1)'
  if (type === 'join' || type === 'union' || type === 'lookup' || type === 'org_match') return 'var(--chart-5)'
  if (type === 'aggregate' || type === 'ratio' || type === 'formula') return 'var(--chart-3)'
  if (type === 'sql' || type === 'python') return 'var(--chart-4)'
  if (type === 'chart' || type === 'output') return 'var(--chart-6)'
  return 'var(--chart-2)'
}

/**
 * 仅依据画布定义中的节点拓扑与 positions 坐标绘制纯 SVG 结构缩略图，不读取任何业务数据。
 */
export function CanvasThumbnail({ plan }: { plan: Plan }) {
  const nodes = plan.nodes
  if (!nodes.length) {
    return (
      <div className="flex h-24 items-center justify-center bg-surface-secondary/50 text-xs text-muted">空白画布</div>
    )
  }

  const coords = new Map<string, { x: number; y: number }>()
  nodes.forEach((node, index) => {
    const pos = plan.positions?.[node.id] as { x?: unknown; y?: unknown } | undefined
    if (
      pos &&
      typeof pos.x === 'number' &&
      Number.isFinite(pos.x) &&
      typeof pos.y === 'number' &&
      Number.isFinite(pos.y)
    ) {
      coords.set(node.id, { x: pos.x / 6, y: pos.y / 6 })
    } else {
      coords.set(node.id, { x: (index % 4) * 44, y: Math.floor(index / 4) * 24 })
    }
  })

  let minX = Infinity
  let minY = Infinity
  let maxX = -Infinity
  let maxY = -Infinity
  for (const pt of coords.values()) {
    minX = Math.min(minX, pt.x)
    minY = Math.min(minY, pt.y)
    maxX = Math.max(maxX, pt.x + NODE_W)
    maxY = Math.max(maxY, pt.y + NODE_H)
  }

  const pad = 12
  const width = Math.max(140, maxX - minX + pad * 2)
  const height = Math.max(56, maxY - minY + pad * 2)
  const viewBox = `${String(minX - pad)} ${String(minY - pad)} ${String(width)} ${String(height)}`

  return (
    <div className="h-24 w-full overflow-hidden bg-surface-secondary/50 p-2" aria-hidden="true">
      <svg viewBox={viewBox} className="h-full w-full" preserveAspectRatio="xMidYMid meet">
        {plan.edges.map((edge) => {
          const from = coords.get(edge.source)
          const to = coords.get(edge.target)
          if (!from || !to) return null
          const x1 = from.x + NODE_W
          const y1 = from.y + NODE_H / 2
          const x2 = to.x
          const y2 = to.y + NODE_H / 2
          const mx = (x1 + x2) / 2
          return (
            <path
              key={edge.id}
              d={`M ${String(x1)} ${String(y1)} C ${String(mx)} ${String(y1)}, ${String(mx)} ${String(y2)}, ${String(x2)} ${String(y2)}`}
              fill="none"
              stroke="var(--border)"
              strokeWidth={1.5}
            />
          )
        })}
        {nodes.map((node) => {
          const pt = coords.get(node.id)
          if (!pt) return null
          const tone = nodeToneColor(node.type)
          return (
            <g key={node.id} transform={`translate(${String(pt.x)}, ${String(pt.y)})`}>
              <rect
                width={NODE_W}
                height={NODE_H}
                rx={2.5}
                fill="var(--surface)"
                stroke="var(--border)"
                strokeWidth={1}
              />
              <rect width={3.5} height={NODE_H} rx={1.5} fill={tone} />
            </g>
          )
        })}
      </svg>
    </div>
  )
}
