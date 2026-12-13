import { Button, Input } from '@heroui/react'
import { ChevronDown, ChevronRight, GripVertical } from 'lucide-react'
import { useState } from 'react'
import { formatNumber } from '@/lib/format'
import { icons } from './CanvasGraph'
import { databaseInput, type Catalogue, type Spec } from './schema'

export function NodeLibrary({
  specs,
  disabled,
  add,
}: {
  specs: Catalogue
  disabled: boolean
  add: (spec: Spec) => void
}) {
  const [query, search] = useState('')
  const [closed, toggle] = useState<Set<string>>(new Set())
  const groups = new Map<string, Spec[]>()
  const keyword = query.trim().toLowerCase()
  let count = 0
  const entries = Object.values(specs).sort((a, b) => Number(b.privacy === 'source') - Number(a.privacy === 'source'))
  for (const spec of entries) {
    if (
      (spec.privacy === 'source' && spec.type !== databaseInput) ||
      spec.deprecated ||
      (spec.author_only && !spec.can_add)
    )
      continue
    if (![spec.category, spec.description, spec.label, spec.type].some((s) => s.toLowerCase().includes(keyword)))
      continue
    count++
    const items = groups.get(spec.category) ?? []
    items.push(spec)
    groups.set(spec.category, items)
  }
  return (
    <>
      <div className="flex shrink-0 items-center justify-between border-t border-separator pt-2">
        <h2 className="font-semibold">节点库</h2>
        <span aria-live="polite" className="text-xs text-muted tabular-nums">
          共 {formatNumber(count)} 个
        </span>
      </div>
      <Input
        aria-label="搜索节点"
        placeholder="搜索节点"
        className="w-full min-w-0"
        value={query}
        onChange={(e) => {
          search(e.target.value)
        }}
      />
      <div className="grid min-w-0 shrink-0 content-start gap-2">
        {!groups.size && (
          <p role="status" className="text-xs text-muted">
            没有匹配的节点
          </p>
        )}
        {Array.from(groups, ([category, items]) => (
          <section key={category} className="grid min-w-0 gap-1">
            <h3>
              <Button
                variant="ghost"
                size="sm"
                className="w-full justify-start gap-1 px-1 text-xs text-muted"
                aria-expanded={!!keyword || !closed.has(category)}
                isDisabled={!!keyword}
                onPress={() => {
                  const next = new Set(closed)
                  if (next.has(category)) next.delete(category)
                  else next.add(category)
                  toggle(next)
                }}
              >
                {!keyword && closed.has(category) ? <ChevronRight size={14} /> : <ChevronDown size={14} />}
                {category}
                <span className="ms-auto tabular-nums">{formatNumber(items.length)}</span>
              </Button>
            </h3>
            <div
              className={`${!keyword && closed.has(category) ? 'hidden' : 'grid'} grid-cols-[repeat(auto-fit,minmax(min(160px,100%),1fr))] gap-1`}
            >
              {items.map((spec) => {
                const Icon = icons[spec.icon]
                const enabled = !disabled && spec.can_add
                return (
                  <div
                    className="grid min-w-0"
                    key={spec.type}
                    draggable={enabled}
                    title={spec.description}
                    onDragStart={(e) => {
                      e.dataTransfer.setData('application/x-canvas-node', spec.type)
                    }}
                  >
                    <Button
                      aria-label={spec.label}
                      aria-describedby={`desc-${spec.type}`}
                      variant="ghost"
                      className="h-auto min-w-0 cursor-grab justify-start gap-2 px-1 py-1 text-start whitespace-normal"
                      isDisabled={!enabled}
                      onPress={() => {
                        add(spec)
                      }}
                    >
                      <span className="grid size-6 shrink-0 place-items-center rounded-sm bg-accent-soft text-link">
                        <Icon size={15} />
                      </span>
                      {spec.label}
                      <GripVertical size={14} className="ms-auto shrink-0 text-muted" />
                      <span id={`desc-${spec.type}`} className="sr-only">
                        {spec.description}
                      </span>
                    </Button>
                  </div>
                )
              })}
            </div>
          </section>
        ))}
      </div>
    </>
  )
}
