import { Button, Tabs } from '@heroui/react'
import { Maximize2, Minimize2, PanelBottom } from 'lucide-react'
import { useId, useState, type ReactNode } from 'react'
import type { DatasetItem, NodeStatus } from '@/api/generated/model'
import { formatNumber } from '@/lib/format'
import { address, incoming, structure, type Draft, type Results } from './model'
import { specFor, type Catalogue } from './schema'
import { ResultPanel } from './ResultPanel'

const minimum = 25
const maximum = 70
function clamp(value: number) {
  return Math.max(minimum, Math.min(maximum, Math.round(value)))
}

// 最大化只覆盖工作区，保留画布实例、相机、面板高度与键盘焦点。
export function Workbench({ children, dock }: { children: ReactNode; dock: ReactNode }) {
  const [size, resize] = useState(40)
  const [maximized, maximize] = useState(false)
  const id = useId()
  return (
    <div className="relative flex min-h-[460px] min-w-0 flex-1 flex-col overflow-hidden rounded-lg border border-separator bg-surface shadow-surface">
      <div inert={maximized} className="flex min-h-0 min-w-0 flex-1">
        {children}
      </div>
      <section
        id={id}
        aria-label="节点结果"
        style={{ flexBasis: `${String(size)}%` }}
        className={`flex min-h-0 min-w-0 flex-col bg-surface ${maximized ? 'absolute inset-0 z-20' : 'relative shrink-0'}`}
      >
        {!maximized && (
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
        <div className="absolute end-2 top-3 z-10">
          <Button
            size="sm"
            variant="ghost"
            isIconOnly
            aria-label={maximized ? '还原结果区' : '最大化结果区'}
            onPress={() => {
              maximize(!maximized)
            }}
          >
            {maximized ? <Minimize2 size={16} /> : <Maximize2 size={16} />}
          </Button>
        </div>
        {dock}
      </section>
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
  progress: NodeStatus[]
  stale: Set<string>
  candidate?: boolean
  running: boolean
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
  progress,
  stale,
  candidate,
  running,
  failure,
  disabled,
  hint,
}: Props) {
  const { plan, selected } = draft
  const node = plan.nodes.find((n) => n.id === selected)
  if (!node)
    return (
      <div className="flex h-full min-w-0 flex-col gap-2 px-3 pt-3">
        <h2 className="flex items-center gap-2 font-semibold">
          <PanelBottom size={16} />
          节点结果
        </h2>
        <p className="m-auto pb-6 text-center text-muted">选择一个节点查看输入、输出和运行结果。</p>
      </div>
    )
  const spec = specFor(specs, node.type)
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
  const sourcePort = origin.outputs.find((p) => p.name === output)
  const label = edge ? `${origin.label} · ${sourcePort?.label ?? output}（${source.id}）` : spec.label
  const ports = [
    ...spec.outputs.map((p) => ({ id: `out:${p.name}`, label: `输出 · ${p.label === '输出' ? spec.label : p.label}` })),
    ...edges.map((e) => {
      const input = spec.inputs.find((p) => p.name === e.target_port)
      const parent = plan.nodes.find((n) => n.id === e.source)
      const name = input?.label === '输入' && parent ? specFor(specs, parent.type).label : input?.label
      return {
        id: `in:${e.id}`,
        label: `输入 · ${name ?? e.target_port}${input?.multiple ? ` ${formatNumber(e.ordinal + 1)}` : ''}`,
      }
    }),
  ]
  return (
    <Tabs
      aria-label="节点端口"
      selectedKey={active}
      className="min-h-0 min-w-0 flex-1 gap-1 pt-2"
      onSelectionChange={(id) => {
        const value = String(id)
        if (value.startsWith('in:')) inspectInput(value.slice(3))
        else select(selected, value.slice(4))
      }}
    >
      <Tabs.ListContainer className="ms-2 me-10 w-fit max-w-[calc(100%-3.25rem)] shrink-0">
        <Tabs.List aria-label="选择输入或输出端口">
          {ports.map((p) => (
            <Tabs.Tab key={p.id} id={p.id} className="text-xs whitespace-nowrap">
              {p.label}
              <Tabs.Indicator />
            </Tabs.Tab>
          ))}
        </Tabs.List>
      </Tabs.ListContainer>
      <Tabs.Panel
        key={`${active}:${key}`}
        id={active}
        className="min-h-0 min-w-0 flex-1 overflow-auto overscroll-contain px-3 pb-3"
      >
        <ResultPanel
          key={'display' in source.config ? source.config.display : undefined}
          node={source}
          label={label}
          input={!!edge}
          personal={info.personal}
          grouped={info.grouped}
          result={result ?? schema[key]}
          candidate={!!candidate && !!result}
          status={status}
          stale={stale.has(source.id)}
          waiting={running && !result && !!status}
          failure={!result ? failure : undefined}
          run={() => {
            preview(source.id, output)
          }}
          disabled={disabled}
          hint={hint}
        />
      </Tabs.Panel>
    </Tabs>
  )
}
